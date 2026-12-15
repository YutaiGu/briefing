"""Current round shared by the web process and the worker."""
import json
import os
from uuid import uuid4

from filelock import FileLock
from sqlalchemy.orm import Session

from briefing.config import DATA_DIR
from briefing.db import DELETED, Video, engine

QUEUE_PATH = DATA_DIR / "queue.json"
queue_lock = FileLock(str(QUEUE_PATH) + ".lock")


def new_queue(pid, ids):
    return {
        "pid": pid,
        # Windows venv's python.exe can launch the interpreter as a child.
        "parent_pid": os.getppid(),
        "round": uuid4().hex,
        "waiting": list(ids),
        "running": [],
        "stopping": [],
    }


def read_queue(pid):
    try:
        state = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if pid and (state.get("pid") == pid or (os.name == "nt" and state.get("parent_pid") == pid)):
        return state
    return {}


def save_queue(state):
    temp = QUEUE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state), encoding="utf-8")
    temp.replace(QUEUE_PATH)


def change_queue(pid, round_id, row_id, action):
    with queue_lock:
        state = read_queue(pid)
        if not state or state["round"] != round_id:
            return False
        waiting = state["waiting"]
        if action == "delete" and (row_id in waiting or row_id in state["running"]):
            # Persist first so restarting before the worker polls cannot revive the job.
            with Session(engine) as session:
                pending = session.query(Video).filter(Video.id == row_id, Video.pushed == 0)
                if not pending.update({Video.pushed: DELETED}):
                    return False
                session.commit()
            if row_id in waiting:
                waiting.remove(row_id)
            elif row_id not in state["stopping"]:
                state["stopping"].append(row_id)
        elif action == "up" and row_id in waiting:
            index = waiting.index(row_id)
            if index == 0:
                return False
            waiting[index - 1], waiting[index] = waiting[index], waiting[index - 1]
        elif action == "stop" and row_id in state["running"] and waiting:
            if row_id not in state["stopping"]:
                if len(state["stopping"]) >= len(waiting):
                    return False
                state["stopping"].append(row_id)
        else:
            return False
        save_queue(state)
        return True
