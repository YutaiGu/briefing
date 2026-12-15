import os
import time
from multiprocessing import cpu_count, get_context, parent_process
from typing import NamedTuple

from briefing.config import FFMPEG_DIR, require_config

os.environ["PATH"] = str(FFMPEG_DIR) + os.pathsep + os.environ.get("PATH", "")

from sqlalchemy.orm import Session

from briefing.config import (
    DOWNLOAD_INTERVAL, PROCESS_INTERVAL, PUSHER_INTERVAL,
    POOL_NUM, TRANSCRIBER_LIMIT, SUMMARIZER_LIMIT, PUSHER_LIMIT,
)
from briefing.db import (
    Video, engine, clean_all, init_db, clean_entries, entry_to_payload,
    get_untranscribed, get_unsummarized, get_unpushed,
)
from briefing.downloaders.downloader import downloader, import_external_entries
from briefing.transcriber import _clear_progress, one_transcriber, check_whisper_model
from briefing.summarizer_agent.pipeline import apply_feedback, one_summarizer
from briefing.pusher import push_entries
from briefing import task_queue


class VideoJob(NamedTuple):
    row_id: int
    summarize: bool
    push: bool


def video_jobs(session, process_due, push_due):
    """Reserve each stage's per-round quota, starting with unfinished videos."""
    push_count = 0
    if push_due:
        for video in get_unpushed(session, PUSHER_LIMIT):
            push_count += 1
            yield VideoJob(video.id, summarize=False, push=True)

    if not process_due:
        return

    summary_count = 0
    ready = get_unsummarized(session, SUMMARIZER_LIMIT)
    fresh = get_untranscribed(session, TRANSCRIBER_LIMIT)
    for video in ready + fresh:
        summarize = not SUMMARIZER_LIMIT or summary_count < SUMMARIZER_LIMIT
        push = summarize and push_due and (not PUSHER_LIMIT or push_count < PUSHER_LIMIT)
        if summarize:
            summary_count += 1
        if push:
            push_count += 1
        yield VideoJob(video.id, summarize, push)


def process_video(job: VideoJob):
    row_id, summarize, push = job
    parent = parent_process()
    try:
        with Session(engine) as session:
            video = session.get(Video, row_id)
            if not video or not video.downloaded or video.pushed:
                return

            if not video.transcribed:
                if parent and not parent.is_alive():
                    return
                result = one_transcriber(entry_to_payload(video))
                if not result:
                    return
                video.transcribed = 1
                session.commit()

            if not video.summarized:
                if video.pushed or not summarize or (parent and not parent.is_alive()):
                    return
                result = one_summarizer(entry_to_payload(video))
                if not result:
                    print(f"[summarize error] {video.video_id}")
                    return
                video.tokens = result["tokens"]
                video.cost = result["cost"]
                video.summarized = 1
                session.commit()

            if push and not video.pushed and (not parent or parent.is_alive()):
                push_entries(session, [video])
    except Exception as exc:
        print(f"[video error] row {row_id}: {exc}")


def consume_jobs(pipe):
    try:
        while True:
            process_video(pipe.recv())
            pipe.send(True)
    except (EOFError, BrokenPipeError):
        pass


class VideoWorker:
    """Each process owns its pipe so stopping one cannot disrupt another."""
    def __init__(self):
        context = get_context("spawn")
        self.pipe, child = context.Pipe()
        self.process = context.Process(target=consume_jobs, args=(child,), daemon=True)
        self.process.start()
        child.close()
        self.row_id = None

    def completed(self):
        if self.row_id is None or not self.pipe.poll():
            return False
        try:
            return self.pipe.recv()
        except (EOFError, OSError):
            return False  # A crashed process is removed by the scheduler.

    def close(self):
        self.pipe.close()
        if self.process.is_alive():
            self.process.terminate()
        self.process.join()
        self.process.close()


def run_jobs(jobs, workers, capacity):
    by_id = {job.row_id: job for job in jobs}
    pid = os.getpid()
    state = task_queue.new_queue(pid, by_id)
    with task_queue.queue_lock:
        task_queue.save_queue(state)

    while state["waiting"] or state["running"]:
        with task_queue.queue_lock:
            state = task_queue.read_queue(pid)
            if not state:
                raise RuntimeError("Lost the active queue")
            changed = False
            for worker in workers.copy():
                row_id = worker.row_id
                stopped = row_id in state["stopping"]
                if stopped or not worker.process.is_alive():
                    worker.close()
                    workers.remove(worker)
                    if row_id is None:
                        continue
                    if stopped:
                        state["stopping"].remove(row_id)
                    with Session(engine) as session:
                        video = session.get(Video, row_id)
                        if video and video.video_id:
                            _clear_progress(video.video_id)
                        if stopped and video and not video.pushed:
                            state["waiting"].append(row_id)
                elif worker.completed():
                    worker.row_id = None
                else:
                    continue
                state["running"].remove(row_id)
                changed = True

            while state["waiting"] and len(state["running"]) < capacity:
                worker = next((w for w in workers if w.row_id is None), None)
                if worker is None:
                    worker = VideoWorker()
                    workers.append(worker)
                row_id = state["waiting"].pop(0)
                worker.pipe.send(by_id[row_id])
                worker.row_id = row_id
                state["running"].append(row_id)
                changed = True
            if changed:
                task_queue.save_queue(state)
        if state["running"]:
            time.sleep(0.2)


def run() -> None:
    download_timer = process_timer = pusher_timer = 0
    print("START")
    capacity = min(cpu_count(), POOL_NUM)
    workers = []
    try:
        while True:
            now = time.time()
            if now - download_timer >= DOWNLOAD_INTERVAL:
                with Session(engine) as session:
                    downloader(session)
                download_timer = now
                time.sleep(10)

            now = time.time()
            process_due = now - process_timer >= PROCESS_INTERVAL
            push_due = now - pusher_timer >= PUSHER_INTERVAL
            if process_due or push_due:
                with Session(engine) as session:
                    if process_due:
                        import_external_entries(session)
                        apply_feedback(session)
                    jobs = list(video_jobs(session, process_due, push_due))

                if jobs:
                    run_jobs(jobs, workers, capacity)

                with Session(engine) as session:
                    if process_due:
                        clean_all(session)
                        process_timer = now
                    if push_due:
                        clean_entries(session)
                        pusher_timer = now
            time.sleep(10)
    finally:
        for worker in workers:
            worker.close()


def main():
    require_config()
    init_db()
    check_whisper_model()
    run()


if __name__ == "__main__":
    main()
