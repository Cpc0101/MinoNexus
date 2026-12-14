from __future__ import annotations

FRAME_STEP = 10_000
FRAME_AGENT_SLOT_BASE = 10


def frame_step(case_seq: int, slot: int) -> int:
    return FRAME_STEP + max(0, int(case_seq)) * 10 + int(slot)


def agent_step_idx(case_seq: int, turn: int) -> int:
    slot = FRAME_AGENT_SLOT_BASE + max(1, int(turn))
    return frame_step(case_seq, slot)
