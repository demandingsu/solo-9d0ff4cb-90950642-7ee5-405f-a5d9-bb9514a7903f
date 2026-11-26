"""Frame-accurate trial trimming for individual takes.

A take's continuity pair (entry state, exit state) was originally registered
against the full material. When the editor shortens the material by keeping
only a frame range, that pair may no longer match the surviving frames.

The script supervisor instead registers, per prop, the visible frame segments
of the ORIGINAL material during which the prop keeps one constant on-screen
state. Frame ranges are half-open: a segment ``[start, end)`` contains frames
``start, start+1, ..., end-1``. Segments of one prop never overlap.

The editor then fills in the kept frame range, also half-open. For every prop
the effective appearance is derived from the segments clipped to that range:

  * no clipped segment  -> the prop is cut out entirely (treated as absent);
  * otherwise the entry state is the state of the earliest visible surviving
    frame and the exit state is the state of the latest visible surviving
    frame.

Pulling the trim handles back (widening the kept range) never destroys the
original annotations: segments are stored independently of the trim range, and
disabling trial trimming falls back to the manually registered pairs.

This module only performs pure validation / derivation; persistence lives in
``app.py`` and the continuity solver stays unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass

from continuity import Prop


@dataclass(frozen=True)
class Segment:
    """A half-open [start, end) frame range with one constant prop state."""

    start: int
    end: int
    state: str


def parse_frame(raw: str, field_name: str) -> int:
    """Parse a non-negative integer frame number; raise ValueError otherwise."""
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{field_name}不能为空。")
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name}必须是非负整数帧号。") from None
    if value < 0:
        raise ValueError(f"{field_name}必须是非负整数帧号。")
    return value


def parse_trim(raw_start: str, raw_end: str) -> tuple[int, int]:
    """Parse the kept [start, end) range from form input."""
    start = parse_frame(raw_start, "保留起帧")
    end = parse_frame(raw_end, "保留止帧")
    if end <= start:
        raise ValueError("保留区间含起帧、不含止帧，止帧必须大于起帧。")
    return start, end


def parse_segments(
    form, prop: Prop
) -> list[Segment]:
    """Read one prop's frame-segment rows from an HTML form's getlist arrays.

    Blank rows (all three fields empty) are ignored; partially filled rows are
    rejected. The surviving rows are validated for ordering and
    non-overlap and returned sorted by start frame.
    """
    starts = form.getlist(f"seg_{prop.id}_start")
    ends = form.getlist(f"seg_{prop.id}_end")
    states = form.getlist(f"seg_{prop.id}_state")
    if not (len(starts) == len(ends) == len(states)):
        raise ValueError(f"「{prop.name}」的帧段表单数据不完整。")

    segments: list[Segment] = []
    for index, (raw_start, raw_end, state) in enumerate(
        zip(starts, ends, states), start=1
    ):
        start_text = (raw_start or "").strip()
        end_text = (raw_end or "").strip()
        state_text = (state or "").strip()
        if not start_text and not end_text and not state_text:
            continue
        if not start_text or not end_text or not state_text:
            raise ValueError(
                f"「{prop.name}」第 {index} 个帧段不完整：起帧、止帧和状态都要填写。"
            )
        start = parse_frame(start_text, f"「{prop.name}」第 {index} 段起帧")
        end = parse_frame(end_text, f"「{prop.name}」第 {index} 段止帧")
        if end <= start:
            raise ValueError(
                f"「{prop.name}」第 {index} 段的止帧必须大于起帧（区间含起不含止）。"
            )
        if state_text not in prop.states:
            raise ValueError(f"「{prop.name}」第 {index} 段的状态「{state_text}」无效。")
        segments.append(Segment(start=start, end=end, state=state_text))

    segments.sort(key=lambda item: item.start)
    for previous, current in zip(segments, segments[1:]):
        if current.start < previous.end:
            raise ValueError(
                f"「{prop.name}」的可见帧段不能重叠："
                f"[{previous.start}, {previous.end}) 与 [{current.start}, {current.end}) 冲突。"
            )
    return segments


def clip_segments(
    segments: list[Segment], trim_start: int, trim_end: int
) -> list[Segment]:
    """Intersect each half-open segment with the kept [trim_start, trim_end)."""
    clipped: list[Segment] = []
    for segment in segments:
        start = max(segment.start, trim_start)
        end = min(segment.end, trim_end)
        if start < end:
            clipped.append(Segment(start=start, end=end, state=segment.state))
    return clipped


def derive_presence(
    segments_by_prop: dict[int, list[Segment]],
    trim_start: int,
    trim_end: int,
) -> dict[int, tuple[str, str]]:
    """Derive effective (entry, exit) pairs for every prop kept on screen.

    The entry state comes from the earliest visible surviving frame, the exit
    state from the latest visible surviving frame. A prop whose segments are
    all cut away is omitted, which the solver treats as absent from frame.
    """
    presence: dict[int, tuple[str, str]] = {}
    for prop_id, segments in segments_by_prop.items():
        clipped = clip_segments(segments, trim_start, trim_end)
        if not clipped:
            continue
        # Segments are sorted and non-overlapping, so clipping preserves order.
        presence[prop_id] = (clipped[0].state, clipped[-1].state)
    return presence


def cut_prop_ids(
    segments_by_prop: dict[int, list[Segment]],
    trim_start: int,
    trim_end: int,
) -> list[int]:
    """Prop ids that had annotations but are entirely outside the kept range."""
    return sorted(
        prop_id
        for prop_id, segments in segments_by_prop.items()
        if segments and not clip_segments(segments, trim_start, trim_end)
    )
