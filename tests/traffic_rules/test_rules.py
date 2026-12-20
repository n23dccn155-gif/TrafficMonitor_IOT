"""Unit tests for Traffic Rules Engine.
Pure Python unit tests with zero Django dependencies.
"""
import json
import tempfile
from pathlib import Path

import pytest
from src.traffic_monitor.traffic_rules.engine import RuleEngine
from src.traffic_monitor.traffic_rules.geometry import (
    line_segment_intersection,
    point_in_polygon,
    vector_angle_degrees,
)
from src.traffic_monitor.traffic_rules.schemas import (
    DirectionRegion,
    RoadConfig,
    SceneConfig,
    SignalChange,
    SignalTimeline,
    StopLine,
    TrackFrame,
    TrackObservation,
)
from src.traffic_monitor.traffic_rules.signal_controller import (
    FakeSerialAdapter,
    TimelineGenerator,
)


@pytest.fixture
def sample_scene():
    return SceneConfig(
        scene_id="test_intersection",
        version=1,
        source_id="test_video.mp4",
        reference_size=[1000, 1000],
        reference_frame_ms=0,
        roads={
            "A": RoadConfig(
                name="Đường A (Bắc - Nam)",
                signal_group="A",
                center_boundary=[[500, 0], [500, 1000]],
                direction_regions=[
                    DirectionRegion(
                        id="A1",
                        name="A1 Xuống",
                        polygon=[[0, 0], [500, 0], [500, 1000], [0, 1000]],
                        allowed_direction=[0.0, 1.0],  # Going down
                    ),
                    DirectionRegion(
                        id="A2",
                        name="A2 Lên",
                        polygon=[[500, 0], [1000, 0], [1000, 1000], [500, 1000]],
                        allowed_direction=[0.0, -1.0],  # Going up
                    ),
                ],
                stop_lines=[
                    StopLine(id="stop_A1", direction_region_id="A1", line=[[0, 300], [500, 300]]),
                    StopLine(id="stop_A2", direction_region_id="A2", line=[[500, 700], [1000, 700]]),
                ],
            )
        },
        intersection_polygon=[[400, 400], [600, 400], [600, 600], [400, 600]],
    )


@pytest.fixture
def sample_timeline():
    return SignalTimeline(
        timeline_id="test_timeline",
        version=1,
        video_id="test_video.mp4",
        mode="simulation",
        changes=[
            SignalChange(at_video_ms=0, phase="A_GREEN", source="simulation", seq=1),
            SignalChange(at_video_ms=1000, phase="A_YELLOW", source="simulation", seq=2),
            SignalChange(at_video_ms=1500, phase="ALL_RED", source="simulation", seq=3),
            SignalChange(at_video_ms=2000, phase="B_GREEN", source="simulation", seq=4),
        ],
    )


def test_geometry_primitives():
    # Point in square
    poly = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert point_in_polygon([5, 5], poly) is True
    assert point_in_polygon([15, 15], poly) is False
    assert all(point_in_polygon(p, poly) for p in ([0, 0], [10, 0], [10, 10], [0, 10], [5, 0]))

    # Line segment intersection
    assert line_segment_intersection([0, 5], [10, 5], [5, 0], [5, 10]) is True
    assert line_segment_intersection([0, 5], [10, 5], [0, 0], [10, 0]) is False

    # Vector angle
    assert vector_angle_degrees([0, 1], [0, 1]) == pytest.approx(0.0)
    assert vector_angle_degrees([0, 1], [0, -1]) == pytest.approx(180.0)
    assert vector_angle_degrees([1, 0], [0, 1]) == pytest.approx(90.0)


def test_wrong_way_single_event_and_30_following_frames(sample_scene, sample_timeline):
    """MANDATORY: Vehicle drives wrong way, triggers EXACTLY 1 event, and continuing

    for 30 subsequent frames generates NO DUPLICATE events.
    """
    engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="run_test")

    # In A1, allowed direction is [0, 1] (going down, y increasing).
    # Vehicle drives upwards (y decreasing): [250, 600] -> [250, 300].
    events = []
    y = 600
    for frame_idx in range(40):
        t_ms = frame_idx * 100
        # Move up by 10 pixels each frame
        y -= 10
        obs = TrackObservation(
            track_id=101,
            vehicle_type="motorcycle",
            bbox_xyxy=[230, y - 40, 270, y],
            ground_point_xy=[250, y],
            trajectory_xy=[[250, y]],
            observation_kind="detection",
        )
        frame = TrackFrame(
            camera_id="CAM_01",
            frame_index=frame_idx,
            video_timestamp_ms=t_ms,
            processing_size=[1000, 1000],
            tracks=[obs],
        )
        evs = engine.process_frame(frame)
        events.extend(evs)

    # Must produce EXACTLY 1 event despite 40 frames!
    assert len(events) == 1
    assert events[0].rule_type == "wrong_way"
    assert events[0].track_id == 101
    assert events[0].event_id == "run_test_seg0_trk101_wrong_way"

    # Re-running the same stream must produce zero new events on locked state
    # (or identical single event if engine is freshly constructed with same input)
    fresh_engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="run_test")
    # Feed first 10 frames
    y2 = 600
    events_second_run = []
    for f in range(10):
        y2 -= 10
        obs = TrackObservation(
            track_id=101,
            bbox_xyxy=[230, y2 - 40, 270, y2],
            ground_point_xy=[250, y2],
            observation_kind="detection",
        )
        events_second_run.extend(
            fresh_engine.process_frame(
                TrackFrame(
                    camera_id="CAM_01",
                    frame_index=f,
                    video_timestamp_ms=f * 100,
                    processing_size=[1000, 1000],
                    tracks=[obs],
                )
            )
        )
    assert len(events_second_run) == 1
    assert events_second_run[0].event_id == events[0].event_id


def test_red_light_single_event_and_30_following_frames(sample_scene, sample_timeline):
    """MANDATORY: Vehicle crosses stop line during RED light at t=1600ms (phase ALL_RED).

    Subsequent 30 frames must NOT generate duplicate events.
    """
    engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="run_test")

    events = []
    # Stop line stop_A1 is at y=300 across x in [0, 500].
    # Vehicle approaches from y=250 and crosses to y=350 at t=1600ms (ALL_RED).
    y = 200
    for frame_idx in range(40):
        t_ms = 1400 + frame_idx * 50  # 1400ms, 1450ms... ALL_RED starts at 1500ms
        y += 10
        obs = TrackObservation(
            track_id=202,
            vehicle_type="car",
            bbox_xyxy=[200, y - 60, 300, y],
            ground_point_xy=[250, y],
            trajectory_xy=[[250, y]],
            observation_kind="detection",
        )
        frame = TrackFrame(
            camera_id="CAM_01",
            frame_index=frame_idx,
            video_timestamp_ms=t_ms,
            processing_size=[1000, 1000],
            tracks=[obs],
        )
        evs = engine.process_frame(frame)
        events.extend(evs)

    # Exactly 1 red_light event!
    assert len(events) == 1
    assert events[0].rule_type == "red_light"
    assert events[0].track_id == 202
    assert "ALL_RED" in events[0].reason


def test_red_light_pass_on_green_no_violation(sample_scene, sample_timeline):
    """Vehicle crosses stop line during GREEN phase (t=200ms -> A_GREEN).

    Should produce 0 violations.
    """
    engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="run_test")

    events = []
    y = 250
    for frame_idx in range(10):
        t_ms = 100 + frame_idx * 50  # All during A_GREEN (0 - 1000ms)
        y += 15
        obs = TrackObservation(
            track_id=303,
            vehicle_type="car",
            bbox_xyxy=[200, y - 60, 300, y],
            ground_point_xy=[250, y],
            observation_kind="detection",
        )
        frame = TrackFrame(
            camera_id="CAM_01",
            frame_index=frame_idx,
            video_timestamp_ms=t_ms,
            processing_size=[1000, 1000],
            tracks=[obs],
        )
        events.extend(engine.process_frame(frame))

    assert len(events) == 0


def test_red_light_pass_on_own_yellow_no_violation(sample_scene, sample_timeline):
    engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="yellow_test")
    events = []
    for index, y in enumerate((270, 290, 310, 330)):
        obs = TrackObservation(track_id=304, ground_point_xy=[250, y],
                               bbox_xyxy=[230, y - 40, 270, y])
        frame = TrackFrame("CAM_01", index, 1100 + index * 100, [1000, 1000], [obs])
        events.extend(engine.process_frame(frame))
    assert not any(event.rule_type == "red_light" for event in events)


def test_red_light_all_yellow_permits_both_signal_groups(sample_scene):
    """ALL_YELLOW (both directions yellow together) is a permitted phase for every group."""
    from copy import deepcopy

    timeline = SignalTimeline(
        timeline_id="all_yellow_timeline",
        version=1,
        video_id="test_video.mp4",
        mode="manual_annotation",
        changes=[
            SignalChange(at_video_ms=0, phase="A_GREEN", source="manual_annotation", seq=1),
            SignalChange(at_video_ms=1000, phase="ALL_YELLOW", source="manual_annotation", seq=2),
            SignalChange(at_video_ms=4000, phase="B_GREEN", source="manual_annotation", seq=3),
        ],
    )

    for group in ("A", "B"):
        scene = deepcopy(sample_scene)
        road = scene.roads["A"]
        road.signal_group = group
        scene.roads = {group: road}

        engine = RuleEngine(scene=scene, timeline=timeline, rule_run_id=f"all_yellow_{group}")
        class CountingRule:
            def __init__(self):
                self.calls = 0
            def reset(self):
                pass
            def evaluate(self, *args):
                self.calls += 1
                return None
        counting_rule = CountingRule()
        engine.rules.append(counting_rule)
        events = []
        y = 200
        for frame_idx in range(40):
            t_ms = 1400 + frame_idx * 50  # crossing lands inside the ALL_YELLOW window
            y += 10
            obs = TrackObservation(
                track_id=707,
                vehicle_type="car",
                bbox_xyxy=[200, y - 60, 300, y],
                ground_point_xy=[250, y],
                trajectory_xy=[[250, y]],
                observation_kind="detection",
            )
            frame = TrackFrame("CAM_01", frame_idx, t_ms, [1000, 1000], [obs])
            events.extend(engine.process_frame(frame))
        assert events == [], f"ALL_YELLOW must be permitted for group {group}: {events}"
        assert counting_rule.calls == 0


def test_red_light_uses_estimated_crossing_time_at_phase_change(sample_scene, sample_timeline):
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule

    def crossing(first_ms, first_y, second_ms, second_y, track_id):
        rule = RedLightRule(f"phase_{track_id}")
        events = []
        for index, (at_ms, y) in enumerate(((first_ms, first_y), (second_ms, second_y))):
            obs = TrackObservation(track_id=track_id, ground_point_xy=[250, y],
                                   bbox_xyxy=[230, y - 40, 270, y])
            frame = TrackFrame("CAM_01", index, at_ms, [1000, 1000], [obs])
            event = rule.evaluate(obs, frame, sample_scene, sample_timeline)
            if event:
                events.append(event)
        return events

    # The second frame is red, but this car crossed during the earlier green.
    assert crossing(900, 290, 1600, 430, 305) == []
    # This car crosses exactly when ALL_RED starts.
    red_events = crossing(1400, 290, 1600, 310, 306)
    assert len(red_events) == 1
    assert red_events[0].event_timestamp_ms == 1500


def test_lane_encroachment_single_event(sample_scene, sample_timeline):
    """Vehicle in A1 (x < 500) crosses center_boundary (x=500) into A2 (x > 500).

    Should trigger exactly 1 lane_encroachment event.
    """
    engine = RuleEngine(scene=sample_scene, timeline=sample_timeline, rule_run_id="run_test")

    events = []
    x = 480
    for frame_idx in range(35):
        t_ms = frame_idx * 100
        x += 5  # Crosses 500 into A2 outside intersection (y=150)
        obs = TrackObservation(
            track_id=404,
            vehicle_type="motorcycle",
            bbox_xyxy=[x - 20, 120, x + 20, 160],
            ground_point_xy=[x, 160],
            observation_kind="detection",
        )
        frame = TrackFrame(
            camera_id="CAM_01",
            frame_index=frame_idx,
            video_timestamp_ms=t_ms,
            processing_size=[1000, 1000],
            tracks=[obs],
        )
        events.extend(engine.process_frame(frame))

    assert len(events) == 1
    assert events[0].rule_type == "lane_encroachment"
    assert events[0].track_id == 404


def test_lane_history_resets_outside_drawn_road(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.lane_crossing import LaneEncroachmentRule

    rule = LaneEncroachmentRule("outside_test")
    events = []
    for index, x in enumerate((450, -20, 520, 530, 540, 550)):
        obs = TrackObservation(track_id=405, ground_point_xy=[x, 150],
                               bbox_xyxy=[x - 10, 110, x + 10, 150])
        frame = TrackFrame("CAM_01", index, index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert events == []


def test_lane_encroachment_requires_distance_beyond_center_line(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.lane_crossing import LaneEncroachmentRule

    rule = LaneEncroachmentRule("buffer_test")
    events = []
    for index, x in enumerate((480, 503, 504, 505, 510, 515, 520)):
        obs = TrackObservation(track_id=406, ground_point_xy=[x, 150],
                               bbox_xyxy=[x - 10, 110, x + 10, 150])
        frame = TrackFrame("CAM_01", index, index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert len(events) == 1
    assert events[0].event_timestamp_ms == 400


def test_lane_confirmation_resets_after_missing_detection(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.lane_crossing import LaneEncroachmentRule

    rule = LaneEncroachmentRule("lane_gap_test")
    events = []
    for frame_index, x in ((0, 480), (1, 510), (2, 515), (4, 520), (5, 525)):
        obs = TrackObservation(track_id=407, ground_point_xy=[x, 150],
                               bbox_xyxy=[x - 10, 110, x + 10, 150])
        frame = TrackFrame("CAM_01", frame_index, frame_index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert events == []


def test_wrong_way_confirmation_resets_after_missing_detection(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.wrong_way import WrongWayRule

    rule = WrongWayRule("wrong_gap_test")
    events = []
    for frame_index, y in ((0, 600), (1, 570), (2, 540), (4, 510), (5, 480)):
        obs = TrackObservation(track_id=408, ground_point_xy=[250, y],
                               bbox_xyxy=[230, y - 40, 270, y])
        frame = TrackFrame("CAM_01", frame_index, frame_index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert events == []


def test_crossing_inside_intersection_does_not_count_as_lane_encroachment(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.lane_crossing import LaneEncroachmentRule

    rule = LaneEncroachmentRule("intersection_test")
    events = []
    for index, (x, y) in enumerate([(450, 350), (450, 500), (550, 650), (550, 650), (550, 650)]):
        obs = TrackObservation(track_id=10, ground_point_xy=[x, y],
                               bbox_xyxy=[x - 10, y - 20, x + 10, y])
        frame = TrackFrame("CAM_01", index, index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert events == []


def test_wrong_way_history_resets_when_region_changes(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.wrong_way import WrongWayRule

    rule = WrongWayRule("region_test")
    events = []
    for index, (x, y) in enumerate([(450, 100), (450, 120), (550, 300),
                                    (550, 290), (550, 280), (550, 270)]):
        obs = TrackObservation(track_id=11, ground_point_xy=[x, y],
                               bbox_xyxy=[x - 10, y - 20, x + 10, y])
        frame = TrackFrame("CAM_01", index, index * 100, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, None)
        if event:
            events.append(event)
    assert events == []


def test_green_crossing_one_line_does_not_hide_later_red_crossing(sample_scene, sample_timeline):
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule

    rule = RedLightRule("second_line_test")
    events = []
    for index, (x, y, at_ms) in enumerate([(250, 250, 100), (250, 350, 200),
                                          (750, 750, 1400), (750, 650, 1600)]):
        obs = TrackObservation(track_id=12, ground_point_xy=[x, y],
                               bbox_xyxy=[x - 10, y - 20, x + 10, y])
        frame = TrackFrame("CAM_01", index, at_ms, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, sample_timeline)
        if event:
            events.append(event)
    assert len(events) == 1
    assert "stop_A2" in events[0].reason


def test_red_light_stopping_exactly_on_stop_line_is_not_a_violation(sample_scene, sample_timeline):
    """crossing_fraction == 1.0 means the car stops on the line, not past it."""
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule

    rule = RedLightRule("exact_line_test")
    events = []
    # stop_A1 is horizontal at y=300 across x in [0, 500]; ALL_RED starts at 1500ms.
    for index, (y, at_ms) in enumerate(((290, 1500), (300, 1600))):
        obs = TrackObservation(track_id=801, ground_point_xy=[250, y],
                               bbox_xyxy=[230, y - 40, 270, y])
        frame = TrackFrame("CAM_01", index, at_ms, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, sample_timeline)
        if event:
            events.append(event)
    assert events == []


def test_red_light_ignores_long_detection_gap(sample_scene, sample_timeline):
    """A detection missing for longer than max_gap_ms must not be connected."""
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule

    rule = RedLightRule("gap_test", max_gap_ms=1500)
    events = []
    for index, (y, at_ms) in enumerate(((250, 1400), (400, 4000))):
        obs = TrackObservation(track_id=802, ground_point_xy=[250, y],
                               bbox_xyxy=[230, y - 40, 270, y])
        frame = TrackFrame("CAM_01", index, at_ms, [1000, 1000], [obs])
        event = rule.evaluate(obs, frame, sample_scene, sample_timeline)
        if event:
            events.append(event)
    assert events == []


def test_signal_timeline_same_ms_changes_sort_by_seq():
    timeline = SignalTimeline(
        timeline_id="same_ms", version=1, video_id="v", mode="simulation",
        changes=[
            SignalChange(at_video_ms=1000, phase="B_GREEN", seq=2),
            SignalChange(at_video_ms=1000, phase="A_YELLOW", seq=1),
        ],
    )
    assert timeline.get_phase_at(999) == "UNKNOWN"
    assert timeline.get_phase_at(1000) == "B_GREEN"


@pytest.mark.parametrize("duration_key", ["a_green_sec", "b_green_sec", "yellow_sec", "all_red_sec"])
def test_timeline_generator_rejects_sub_millisecond_durations(duration_key):
    with pytest.raises(ValueError):
        TimelineGenerator.generate_timed(duration_ms=1000, **{duration_key: 0.0001})


def test_timeline_generator_never_concurrent_green():
    """Verify TimelineGenerator strict invariant: A_GREEN and B_GREEN NEVER overlap."""
    timeline = TimelineGenerator.generate_timed(
        duration_ms=60000,
        a_green_sec=5.0,
        b_green_sec=5.0,
        yellow_sec=2.0,
        all_red_sec=1.0,
    )

    # Check every 500ms across 60 seconds: strictly 6-state single-axis FSM
    for t_ms in range(0, 60000, 500):
        phase = timeline.get_phase_at(t_ms)
        assert phase in ("A_GREEN", "A_YELLOW", "ALL_RED_AFTER_A", "B_GREEN", "B_YELLOW", "ALL_RED_AFTER_B")
        # Ensure phase is a single atomic state
        assert not (phase == "A_GREEN" and phase == "B_GREEN")


def test_timeline_generator_asymmetric_all_red_and_zero_skip():
    tl = TimelineGenerator.generate_timed(
        duration_ms=73000,
        a_green_sec=40.0,
        b_green_sec=20.0,
        yellow_a_sec=2.0,
        yellow_b_sec=2.0,
        all_red_after_a_sec=3.0,
        all_red_after_b_sec=6.0,
    )
    assert [(c.at_video_ms, c.phase) for c in tl.changes] == [
        (0, "A_GREEN"),
        (40000, "A_YELLOW"),
        (42000, "ALL_RED_AFTER_A"),
        (45000, "B_GREEN"),
        (65000, "B_YELLOW"),
        (67000, "ALL_RED_AFTER_B"),
    ]

    tl_zero = TimelineGenerator.generate_timed(
        duration_ms=20000,
        a_green_sec=5.0,
        b_green_sec=4.0,
        yellow_a_sec=2.0,
        yellow_b_sec=1.0,
        all_red_after_a_sec=0.0,
        all_red_after_b_sec=0.0,
    )
    assert all("ALL_RED" not in c.phase for c in tl_zero.changes)


def test_fake_serial_adapter():
    adapter = FakeSerialAdapter()
    assert adapter.is_connected() is True

    ack = adapter.send_phase("A_GREEN", command_id=1)
    assert ack["status"] == "ACK"
    assert ack["phase"] == "A_GREEN"
    assert ack["command_id"] == 1
    assert ack["seq"] == 1

    # Bad phase rejection
    bad_ack = adapter.send_phase("INVALID_PHASE", command_id=2)
    assert bad_ack["status"] == "REJECTED"

    # Disconnected adapter
    disconnected_adapter = FakeSerialAdapter(simulate_disconnect=True)
    assert disconnected_adapter.is_connected() is False
    err_ack = disconnected_adapter.send_phase("A_GREEN", command_id=3)
    assert err_ack["status"] == "ERROR"


def test_rule_engine_prunes_stale_track_history(sample_scene):
    engine = RuleEngine(scene=sample_scene, timeline=None, rule_run_id="prune_run")
    frame0 = TrackFrame(
        camera_id="CAM_01", frame_index=0, video_timestamp_ms=0, processing_size=[1000, 1000],
        tracks=[TrackObservation(track_id=88, ground_point_xy=[250, 100], bbox_xyxy=[230, 60, 270, 100])],
    )
    engine.process_frame(frame0)
    assert all(("seg0", 88) in rule._track_history for rule in engine.rules[:2])

    for rule in engine.rules:
        rule.prune(current_frame_index=700, current_ms=70_000)
    assert all(("seg0", 88) not in rule._track_history for rule in engine.rules)


def test_red_light_ignores_backward_timestamp(sample_scene, sample_timeline):
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule

    rule = RedLightRule("backward_ts")
    f1 = TrackFrame(
        "CAM_01", 0, 1600, [1000, 1000],
        [TrackObservation(track_id=15, ground_point_xy=[250, 280], bbox_xyxy=[230, 240, 270, 280])],
    )
    f2 = TrackFrame(
        "CAM_01", 1, 1550, [1000, 1000],
        [TrackObservation(track_id=15, ground_point_xy=[250, 320], bbox_xyxy=[230, 280, 270, 320])],
    )
    assert rule.evaluate(f1.tracks[0], f1, sample_scene, sample_timeline) is None
    assert rule.evaluate(f2.tracks[0], f2, sample_scene, sample_timeline) is None


def test_pyserial_adapter_rejects_error_response(monkeypatch):
    import sys
    from types import SimpleNamespace
    from src.traffic_monitor.traffic_rules.signal_controller import PySerialAdapter

    class FakePort:
        is_open = True

        def reset_input_buffer(self):
            pass

        def write(self, _data):
            pass

        def readline(self):
            return b"ERROR invalid_command\n"

        def close(self):
            self.is_open = False

    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *a, **kw: FakePort()))
    monkeypatch.setattr("src.traffic_monitor.traffic_rules.signal_controller.time.sleep", lambda _: None)
    adapter = PySerialAdapter(port="COM3")
    res = adapter.send_phase("A_GREEN", command_id=7)
    assert res["status"] == "ERROR"
    assert "ERROR invalid_command" in res["error"]
    adapter.close()
    assert adapter.is_connected() is False


def test_wrong_way_detects_uturn_and_ignores_brief_reverse(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.wrong_way import WrongWayRule

    rule = WrongWayRule("uturn_run")
    # Vehicle drives legally downward for 12 frames, then U-turns upwards in the same lane.
    ys_uturn = [100 + i * 10 for i in range(12)] + [210 - j * 10 for j in range(1, 12)]
    uturn_events = []
    for idx, y in enumerate(ys_uturn):
        frame = TrackFrame(
            camera_id="CAM_01", frame_index=idx, video_timestamp_ms=idx * 100,
            processing_size=[1000, 1000],
            tracks=[TrackObservation(
                track_id=501, vehicle_type="car",
                bbox_xyxy=[200, y - 30, 240, y], ground_point_xy=[220, y],
            )],
        )
        ev = rule.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            uturn_events.append(ev)
    assert len(uturn_events) == 1
    assert uturn_events[0].rule_type == "wrong_way"

    # Brief 1-2 frame backup followed by forward movement must NOT trigger a false positive.
    rule_brief = WrongWayRule("brief_backup_run")
    ys_backup = [100, 120, 140, 125, 110, 130, 150, 170]
    brief_events = []
    for idx, y in enumerate(ys_backup):
        frame = TrackFrame(
            camera_id="CAM_01", frame_index=idx, video_timestamp_ms=idx * 100,
            processing_size=[1000, 1000],
            tracks=[TrackObservation(
                track_id=502, vehicle_type="car",
                bbox_xyxy=[200, y - 30, 240, y], ground_point_xy=[220, y],
            )],
        )
        ev = rule_brief.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            brief_events.append(ev)
    assert brief_events == []


def test_live_rule_engine_tolerates_single_dropped_frame_and_confirms_faster(sample_scene, sample_timeline):
    """Chế độ Live (2 frame, max_frame_gap=2) bắt ngược chiều & lấn vạch nhanh và không mất chuỗi khi hở 1 frame."""
    engine = RuleEngine(
        scene=sample_scene,
        timeline=sample_timeline,
        rule_run_id="live_fast_rule",
        wrong_way_min_frames=2,
        wrong_way_min_displacement_px=15.0,
        lane_min_frames=2,
        max_frame_gap=2,
    )
    events = []
    # Xe đi ngược chiều trong A1, hở mất frame_index=2 nhưng vẫn bắt được ở frame_index=3.
    for frame_idx, y in ((0, 700), (1, 660), (3, 620)):
        frame = TrackFrame(
            camera_id="CAM_01", frame_index=frame_idx, video_timestamp_ms=frame_idx * 100,
            processing_size=[1000, 1000],
            tracks=[TrackObservation(
                track_id=801, vehicle_type="car",
                bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y],
            )],
        )
        events.extend(engine.process_frame(frame))
    assert [(e.rule_type, e.track_id) for e in events] == [("wrong_way", 801)]

    # Xe lấn sang làn đối diện (x > 508), hở 1 frame vẫn bắt sau 2 lần xác nhận.
    lane_events = []
    for frame_idx, x in ((10, 480), (11, 515), (13, 520)):
        frame = TrackFrame(
            camera_id="CAM_01", frame_index=frame_idx, video_timestamp_ms=frame_idx * 100,
            processing_size=[1000, 1000],
            tracks=[TrackObservation(
                track_id=802, vehicle_type="car",
                bbox_xyxy=[x - 15, 110, x + 15, 150], ground_point_xy=[x, 150],
            )],
        )
        lane_events.extend(engine.process_frame(frame))
    assert [(e.rule_type, e.track_id) for e in lane_events] == [("lane_encroachment", 802)]


def test_wrong_way_live_survives_dropout_jitter_edge_and_centerline(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.wrong_way import WrongWayRule

    # 1) 4 dropped frames (frame_index skips 2..5 within 2000ms) still trigger on next confirmed detection
    rule_drop = WrongWayRule(
        "ww_drop", min_displacement_px=12.0, min_consecutive_frames=2,
        angle_threshold_deg=115.0, max_gap_ms=2000, max_history_points=60,
    )
    events = []
    for fidx, ts, y in ((0, 0, 700), (1, 100, 680), (6, 600, 660)):
        frame = TrackFrame("CAM_01", fidx, ts, [1000, 1000], [
            TrackObservation(track_id=901, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        ev = rule_drop.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            events.append(ev)
    assert len(events) == 1 and events[0].rule_type == "wrong_way"

    # 2) Small +3px forward bbox jitter pauses without wiping previous confirmation
    rule_jit = WrongWayRule(
        "ww_jit", min_displacement_px=12.0, min_consecutive_frames=2,
        angle_threshold_deg=115.0, max_gap_ms=2000, forward_jitter_px=4.0,
    )
    events = []
    for fidx, y in enumerate((700, 680, 683, 660)):
        frame = TrackFrame("CAM_01", fidx, fidx * 100, [1000, 1000], [
            TrackObservation(track_id=902, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        ev = rule_jit.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            events.append(ev)
    assert len(events) == 1

    # 3a) Bottom point slightly outside left border (-5px) still matches via bbox center fallback
    rule_edge = WrongWayRule(
        "ww_edge", min_displacement_px=12.0, min_consecutive_frames=2,
        angle_threshold_deg=115.0, max_gap_ms=2000, center_fallback=True, region_hysteresis_px=6.0,
    )
    events = []
    for fidx, (x, y) in enumerate(((10, 700), (-5, 685), (-2, 665))):
        frame = TrackFrame("CAM_01", fidx, fidx * 100, [1000, 1000], [
            TrackObservation(track_id=903, vehicle_type="car", bbox_xyxy=[x - 15, y - 40, x + 25, y], ground_point_xy=[x, y]),
        ])
        ev = rule_edge.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            events.append(ev)
    assert len(events) == 1

    # 3b) Centerline wobble (+3px into A2 across x=500) preserves A1 region via hysteresis
    events = []
    for fidx, (x, y) in enumerate(((497, 700), (503, 685), (498, 665))):
        frame = TrackFrame("CAM_01", fidx, fidx * 100, [1000, 1000], [
            TrackObservation(track_id=904, vehicle_type="car", bbox_xyxy=[x - 20, y - 40, x + 20, y], ground_point_xy=[x, y]),
        ])
        ev = rule_edge.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            events.append(ev)
    assert len(events) == 1


def test_red_light_opposite_lane_wrong_way_penetration_and_rearm(sample_scene):
    """Wrong-way car running red across extended stop line triggers both wrong_way & red_light;
    parked car jittering across stop line triggers 0 events."""
    timeline = SignalTimeline(
        timeline_id="tl_ww_rl", version=1, video_id="live", mode="live",
        changes=[
            SignalChange(at_video_ms=0, phase="B_GREEN", seq=1),
            SignalChange(at_video_ms=2000, phase="A_GREEN", seq=2),
        ],
    )
    engine = RuleEngine(
        scene=sample_scene, timeline=timeline, rule_run_id="live_combo",
        wrong_way_min_frames=2, wrong_way_min_displacement_px=12.0,
        wrong_way_max_gap_ms=2000, red_light_max_gap_ms=2200,
        red_light_min_penetration_px=8.0, red_light_allow_opposite_lane_entry=True,
        red_light_stop_line_margin_px=18.0, rearm_cooldown_ms=8000,
    )
    # Track 1 drives wrong-way UP in A1 (x=250) past y=700 (extended stop_A2!) while phase is B_GREEN (Road A is RED).
    # First frame is tentative (seeds history without emitting), subsequent confirmed frames emit wrong_way + red_light!
    events = []
    for fidx, (y, qual) in enumerate(((735, "tentative"), (715, "confirmed"), (685, "confirmed"), (660, "confirmed"))):
        frame = TrackFrame("CAM_01", fidx, fidx * 100, [1000, 1000], [
            TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y], track_quality=qual),
        ])
        if fidx == 0:
            assert engine.process_frame(frame) == []
            continue
        events.extend(engine.process_frame(frame))
    types = {e.rule_type for e in events}
    assert types == {"wrong_way", "red_light"}

    # Parked car jittering +-2px across stop_A1 (y=300) while A is RED -> 0 events!
    parked_events = []
    for fidx, y in enumerate((299, 301, 299, 302, 299)):
        frame = TrackFrame("CAM_01", 20 + fidx, 500 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=2, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        parked_events.extend(engine.process_frame(frame))
    assert not any(e.rule_type == "red_light" for e in parked_events)

    # Slow creeping car crosses y=300 gradually -> only triggers once penetration hits >= 8px (y=309)
    creep_events = []
    for fidx, y in enumerate((298, 301, 304, 309)):
        frame = TrackFrame("CAM_01", 25 + fidx, 600 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=20, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        evs = engine.process_frame(frame)
        if fidx < 3:
            assert not any(e.rule_type == "red_light" for e in evs)
        creep_events.extend(evs)
    assert len([e for e in creep_events if e.rule_type == "red_light"]) == 1

    # Exiting car (going UP legally out of intersection across stop_A1 while A is RED) -> 0 events
    exit_events = []
    for fidx, y in enumerate((320, 280, 250)):
        frame = TrackFrame("CAM_01", 30 + fidx, 1000 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=3, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        exit_events.extend(engine.process_frame(frame))
    assert not any(e.rule_type == "red_light" for e in exit_events)

    # Car 4 crosses stop_A1 during A_GREEN, reverses behind it, then runs RED -> permitted flag cleared & caught!
    timeline_swap = SignalTimeline(
        timeline_id="tl_swap", version=1, video_id="live", mode="live",
        changes=[SignalChange(at_video_ms=0, phase="A_GREEN", seq=1), SignalChange(at_video_ms=1000, phase="B_GREEN", seq=2)],
    )
    from src.traffic_monitor.traffic_rules.rules.red_light import RedLightRule
    rl = RedLightRule("rl_reverse_reset", min_penetration_px=8.0)
    green_then_red = [
        (0, 290), (200, 315),   # crosses on A_GREEN
        (1100, 280),            # reverses >= 15px behind cross_pt -> clears permitted flag
        (1300, 320),            # runs RED on B_GREEN -> must trigger red_light!
    ]
    rl_events = []
    for fidx, (ts, y) in enumerate(green_then_red):
        frame = TrackFrame("CAM_01", fidx, ts, [1000, 1000], [
            TrackObservation(track_id=4, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        ev = rl.evaluate(frame.tracks[0], frame, sample_scene, timeline_swap)
        if ev:
            rl_events.append(ev)
    assert len(rl_events) == 1

    # Rearm cooldown: track 1 returns to legal driving / intersection for >= 8000ms, then runs red again -> _2 event_id
    for fidx, (ts, y) in enumerate(((1000, 500), (9500, 280))):  # inside intersection [400..600], then before stop_A1
        frame = TrackFrame("CAM_01", 40 + fidx, ts, [1000, 1000], [
            TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])
        engine.process_frame(frame)
    timeline.changes.append(SignalChange(at_video_ms=9400, phase="B_GREEN", seq=3))
    frame_re = TrackFrame("CAM_01", 42, 9700, [1000, 1000], [
        TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[230, 285, 270, 325], ground_point_xy=[250, 325]),
    ])
    second_evs = engine.process_frame(frame_re)
    assert any(e.rule_type == "red_light" and e.event_id.endswith("_red_light_2") for e in second_evs)


def test_lane_encroachment_live_preserves_origin_across_dropout(sample_scene):
    from src.traffic_monitor.traffic_rules.rules.lane_crossing import LaneEncroachmentRule

    rule = LaneEncroachmentRule("lane_ms", buffer_distance_px=5.0, min_consecutive_frames=2, max_gap_ms=2000)
    events = []
    # Origin in A1 (x=480), crosses to x=512, drops 4 frames (400ms < 2000ms), seen at x=515 -> triggers,
    # then returns legally to x=480 -> does NOT false-trigger in reverse.
    for fidx, ts, x in ((0, 0, 480), (1, 100, 512), (6, 600, 515), (7, 700, 480), (8, 800, 470)):
        frame = TrackFrame("CAM_01", fidx, ts, [1000, 1000], [
            TrackObservation(track_id=950, vehicle_type="car", bbox_xyxy=[x - 15, 110, x + 15, 150], ground_point_xy=[x, 150]),
        ])
        ev = rule.evaluate(frame.tracks[0], frame, sample_scene, None)
        if ev:
            events.append(ev)
    assert len(events) == 1
    assert "từ vùng A1" in events[0].reason


def test_live_stationary_and_teleport_guards_prevent_false_violations(sample_scene):
    """Xe đứng yên chỉ rung cạnh bbox 14px hoặc nhảy chéo đường -> tuyệt đối 0 vi phạm giả;
    xe chạy thật vẫn bắt nhanh."""
    timeline = SignalTimeline(
        timeline_id="tl_guards", version=1, video_id="live", mode="live",
        changes=[SignalChange(at_video_ms=0, phase="B_GREEN", seq=1)],  # A là ĐỎ
    )
    engine = RuleEngine(
        scene=sample_scene,
        timeline=timeline,
        rule_run_id="live_guards",
        wrong_way_min_frames=2,
        wrong_way_min_displacement_px=22.0,
        wrong_way_angle_threshold_deg=115.0,
        wrong_way_max_gap_ms=2000,
        wrong_way_forward_jitter_px=4.0,
        wrong_way_max_history_points=60,
        wrong_way_center_fallback=True,
        wrong_way_region_hysteresis_px=6.0,
        wrong_way_min_center_displacement_px=18.0,
        wrong_way_max_stationary_iou=0.72,
        wrong_way_max_step_px=260.0,
        lane_min_frames=2,
        lane_buffer_distance_px=8.0,
        lane_max_gap_ms=2000,
        lane_center_fallback=True,
        lane_min_center_displacement_px=18.0,
        lane_max_stationary_iou=0.72,
        lane_max_step_px=260.0,
        red_light_max_gap_ms=2200,
        red_light_min_penetration_px=8.0,
        red_light_allow_opposite_lane_entry=True,
        red_light_stop_line_margin_px=18.0,
        red_light_min_center_displacement_px=16.0,
        red_light_max_stationary_iou=0.75,
        red_light_max_step_px=260.0,
        red_light_require_same_road_destination=True,
        max_frame_gap=2,
        rearm_cooldown_ms=8000,
    )

    # 1) Xe đỗ gần vạch dừng / vạch vàng A1/A2, cạnh đáy rung tới 14px nhưng tâm giữ cố định (y=195..209 -> IoU >= 0.78)
    stationary_boxes = [
        ([230, 140, 290, 290], [260, 290]),
        ([230, 142, 290, 304], [260, 304]),  # đáy trượt 14px qua stop_A1 (y=300), tâm chỉ nhích 8px
        ([232, 139, 292, 289], [262, 289]),
        ([228, 143, 288, 305], [258, 305]),
    ]
    for fidx, (bbox, pt) in enumerate(stationary_boxes):
        ev = engine.process_frame(TrackFrame("CAM_01", fidx, fidx * 100, [1000, 1000], [
            TrackObservation(track_id=101, vehicle_type="car", bbox_xyxy=bbox, ground_point_xy=pt),
        ]))
        assert ev == []

    # 2) Track đỗ ở đỉnh Road A rồi dịch chuyển chéo đường sang điểm ngoài Road A (> 260px hoặc ngoài hướng Road A) -> 0 red_light Road A
    teleport_seq = [
        ([450, 80, 520, 150], [485, 150]),
        ([452, 82, 522, 152], [487, 152]),
        ([800, 350, 880, 410], [840, 410]),
    ]
    for fidx, (bbox, pt) in enumerate(teleport_seq):
        ev = engine.process_frame(TrackFrame("CAM_01", 20 + fidx, 1000 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=102, vehicle_type="car", bbox_xyxy=bbox, ground_point_xy=pt),
        ]))
        assert ev == []

    # 3) Xe thật sự chạy vượt đèn đỏ / ngược chiều / lấn vạch -> bắt đủ và nhanh!
    moving_events = []
    # Ngược chiều ở A1 (760 -> 720 -> 680 -> 645) cắt qua stop_A2 (y=700)
    for fidx, y in enumerate((760, 725, 690, 650)):
        moving_events.extend(engine.process_frame(TrackFrame("CAM_01", 40 + fidx, 2000 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=103, vehicle_type="car", bbox_xyxy=[230, y - 40, 270, y], ground_point_xy=[250, y]),
        ])))
    assert {e.rule_type for e in moving_events} == {"wrong_way", "red_light"}

    # Lấn vạch thật ở Road A (tâm dịch chuyển > 40px từ A1 x=475 sang A2 x=520)
    lane_events = []
    for fidx, x in enumerate((475, 515, 525)):
        lane_events.extend(engine.process_frame(TrackFrame("CAM_01", 50 + fidx, 3000 + fidx * 100, [1000, 1000], [
            TrackObservation(track_id=104, vehicle_type="car", bbox_xyxy=[x - 18, 120, x + 18, 160], ground_point_xy=[x, 160]),
        ])))
    assert any(e.rule_type == "lane_encroachment" for e in lane_events)


def test_live_instant_wrong_way_and_lane_crossing_fire_in_one_frame(sample_scene):
    """Live instant mode: Ngược Chiều và Lấn Vạch (cả Đường B nằm ngang 2 chiều) nổ ngay trong 1 frame;
    visual_tracked đang chạy được chấm, còn static_locked / coasting thuần / xe đứng yên rung 14px -> 0 lỗi."""
    # Xây dựng scene có cả Đường A (dọc) và Đường B (ngang với tim đường y=500)
    cross_scene = SceneConfig.from_dict({
        "scene_id": "cross_instant", "version": 1, "source_id": "live", "reference_size": [1000, 1000],
        "intersection_polygon": [[400, 400], [600, 400], [600, 600], [400, 600]],
        "roads": {
            "A": {
                "name": "Đường A", "signal_group": "A",
                "center_boundary": [[500, 0], [500, 1000]],
                "direction_regions": [
                    {"id": "A1", "name": "A1", "polygon": [[350, 0], [500, 0], [500, 1000], [350, 1000]], "allowed_direction": [0, 1]},
                    {"id": "A2", "name": "A2", "polygon": [[500, 0], [650, 0], [650, 1000], [500, 1000]], "allowed_direction": [0, -1]},
                ],
                "stop_lines": [{"id": "stop_A1", "direction_region_id": "A1", "line": [[350, 400], [500, 400]]}],
            },
            "B": {
                "name": "Đường B", "signal_group": "B",
                "center_boundary": [[0, 500], [1000, 500]],
                "direction_regions": [
                    {"id": "B2", "name": "B2 (Trên)", "polygon": [[0, 350], [1000, 350], [1000, 500], [0, 500]], "allowed_direction": [-1, 0]},
                    {"id": "B1", "name": "B1 (Dưới)", "polygon": [[0, 500], [1000, 500], [1000, 650], [0, 650]], "allowed_direction": [1, 0]},
                ],
                "stop_lines": [],
            },
        },
    })
    timeline = SignalTimeline(
        timeline_id="tl_inst", version=1, video_id="live", mode="live",
        changes=[SignalChange(at_video_ms=0, phase="B_GREEN", seq=1)],
    )
    engine = RuleEngine(
        scene=cross_scene, timeline=timeline, rule_run_id="live_instant",
        wrong_way_min_frames=2, wrong_way_min_displacement_px=16.0, wrong_way_angle_threshold_deg=115.0,
        wrong_way_max_gap_ms=2000, wrong_way_forward_jitter_px=4.0, wrong_way_max_history_points=60,
        wrong_way_center_fallback=True, wrong_way_region_hysteresis_px=2.0,
        wrong_way_min_center_displacement_px=14.0, wrong_way_max_stationary_iou=0.82, wrong_way_max_step_px=260.0,
        wrong_way_instant_displacement_px=18.0, wrong_way_instant_angle_threshold_deg=125.0,
        wrong_way_preserve_transition_anchor=True, wrong_way_use_bbox_center=True, wrong_way_accept_visual_tracked=True,
        lane_min_frames=2, lane_buffer_distance_px=5.0, lane_max_gap_ms=2000, lane_center_fallback=True,
        lane_min_center_displacement_px=12.0, lane_max_stationary_iou=0.84, lane_max_step_px=260.0,
        lane_use_bbox_center=True, lane_instant_crossing_buffer_px=5.0, lane_accept_visual_tracked=True,
        red_light_max_gap_ms=2200, red_light_min_penetration_px=8.0, red_light_allow_opposite_lane_entry=True,
        red_light_stop_line_margin_px=18.0, red_light_min_center_displacement_px=14.0,
        red_light_max_stationary_iou=0.82, red_light_max_step_px=260.0,
        red_light_require_same_road_destination=True, red_light_accept_visual_tracked=True,
        max_frame_gap=2, rearm_cooldown_ms=3000,
    )

    # 1) Xe vừa rời ngã tư (center y=410 trong intersection) đi ngược lên A1 (center y=385 -> bước -25px) -> NỔ NGAY TRONG 1 FRAME!
    ev0 = engine.process_frame(TrackFrame("CAM_01", 0, 0, [1000, 1000], [
        TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[400, 380, 450, 440], ground_point_xy=[425, 440]),
    ]))
    assert ev0 == []
    ev1 = engine.process_frame(TrackFrame("CAM_01", 1, 120, [1000, 1000], [
        TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[400, 355, 450, 415], ground_point_xy=[425, 415]),
    ]))
    assert [e.rule_type for e in ev1] == ["wrong_way"]

    # 2) Lấn vạch Đường B (ngang, tim y=500): xe ở làn trên B2 (box cao 60px, đáy y2=512 đã thò sang B1 nhưng TÂM cy=482 ở B2!)
    # Bước sau tâm xe cắt qua y=500 xuống cy=508 (+26px) -> NỔ NGAY TRONG 1 FRAME!
    assert engine.process_frame(TrackFrame("CAM_01", 2, 200, [1000, 1000], [
        TrackObservation(track_id=2, vehicle_type="car", bbox_xyxy=[150, 452, 240, 512], ground_point_xy=[195, 512]),
    ])) == []
    ev_down = engine.process_frame(TrackFrame("CAM_01", 3, 320, [1000, 1000], [
        TrackObservation(track_id=2, vehicle_type="car", bbox_xyxy=[145, 478, 235, 538], ground_point_xy=[190, 538]),
    ]))
    assert [e.rule_type for e in ev_down] == ["lane_encroachment"]

    # 3) Lấn vạch Đường B chiều ngược lại (từ làn dưới B1 lên làn trên B2): trước đây trễ 50px vì đáy y2, nay nổ ngay trong 1 frame!
    assert engine.process_frame(TrackFrame("CAM_01", 4, 400, [1000, 1000], [
        TrackObservation(track_id=3, vehicle_type="car", bbox_xyxy=[150, 490, 240, 550], ground_point_xy=[195, 550]),
    ])) == []
    ev_up = engine.process_frame(TrackFrame("CAM_01", 5, 520, [1000, 1000], [
        TrackObservation(track_id=3, vehicle_type="car", bbox_xyxy=[155, 462, 245, 522], ground_point_xy=[200, 522]),
    ]))
    assert [e.rule_type for e in ev_up] == ["lane_encroachment"]

    # 4) Xe chạy nhanh bị blur (prediction + visual_tracked=True + static_locked=False) -> vẫn nổ ngược chiều tức khắc!
    assert engine.process_frame(TrackFrame("CAM_01", 6, 600, [1000, 1000], [
        TrackObservation(track_id=4, vehicle_type="car", bbox_xyxy=[400, 260, 450, 320], ground_point_xy=[425, 320]),
    ])) == []
    ev_vis = engine.process_frame(TrackFrame("CAM_01", 7, 720, [1000, 1000], [
        TrackObservation(
            track_id=4, vehicle_type="car", bbox_xyxy=[400, 235, 450, 295], ground_point_xy=[425, 295],
            observation_kind="prediction", visual_tracked=True, static_locked=False,
        ),
    ]))
    assert [e.rule_type for e in ev_vis] == ["wrong_way"]

    # 5) static_locked=True hoặc coasting thuần (visual_tracked=False) -> tuyệt đối 0 vi phạm
    assert engine.process_frame(TrackFrame("CAM_01", 8, 800, [1000, 1000], [
        TrackObservation(track_id=5, vehicle_type="car", bbox_xyxy=[400, 260, 450, 320], ground_point_xy=[425, 320]),
    ])) == []
    assert engine.process_frame(TrackFrame("CAM_01", 9, 920, [1000, 1000], [
        TrackObservation(
            track_id=5, vehicle_type="car", bbox_xyxy=[400, 220, 450, 280], ground_point_xy=[425, 280],
            observation_kind="prediction", visual_tracked=True, static_locked=True,
        ),
    ])) == []
    assert engine.process_frame(TrackFrame("CAM_01", 10, 1040, [1000, 1000], [
        TrackObservation(
            track_id=5, vehicle_type="car", bbox_xyxy=[400, 220, 450, 280], ground_point_xy=[425, 280],
            observation_kind="prediction", visual_tracked=False, static_locked=False,
        ),
    ])) == []

    # 6) Xe đỗ yên sát tim đường & vạch dừng, cạnh đáy rung 14px (IoU ~ 0.90, tâm nhích <= 7px) -> tuyệt đối 0 vi phạm
    for idx, (bx, pt) in enumerate((
        ([395, 250, 455, 390], [425, 390]),
        ([395, 252, 455, 404], [425, 404]),
        ([396, 249, 456, 389], [426, 389]),
    )):
        assert engine.process_frame(TrackFrame("CAM_01", 20 + idx, 1500 + idx * 100, [1000, 1000], [
            TrackObservation(track_id=6, vehicle_type="car", bbox_xyxy=bx, ground_point_xy=pt),
        ])) == []


def test_red_light_composite_independent_phases(sample_scene):
    def run_crossing_a(phase: str):
        timeline = SignalTimeline(
            timeline_id="tl", version=1, video_id="v", mode="live",
            changes=[SignalChange(at_video_ms=0, phase=phase, source="timer", seq=1)],
        )
        engine = RuleEngine(sample_scene, timeline, rule_run_id=f"r_{phase}")
        events = []
        for idx, y in enumerate((250, 320, 380)):
            events.extend(engine.process_frame(TrackFrame("CAM_01", idx, idx * 100, [1000, 1000], [
                TrackObservation(track_id=1, vehicle_type="car", bbox_xyxy=[200, y - 30, 260, y], ground_point_xy=[230, y]),
            ])))
        return [e.rule_type for e in events]

    # Permitted phases for Road A: ALL_GREEN, A_GREEN_B_YELLOW, A_YELLOW_B_GREEN, BOTH_YELLOW
    for allowed_phase in ("ALL_GREEN", "A_GREEN_B_YELLOW", "A_YELLOW_B_GREEN", "BOTH_YELLOW"):
        assert run_crossing_a(allowed_phase) == [], f"{allowed_phase} must allow Road A"

    # Red for Road A: ALL_RED, ALL_RED_AFTER_A, ALL_RED_AFTER_B, B_GREEN, B_YELLOW
    for red_phase in ("ALL_RED", "ALL_RED_AFTER_A", "ALL_RED_AFTER_B", "B_GREEN", "B_YELLOW"):
        assert run_crossing_a(red_phase) == ["red_light"], f"{red_phase} must flag Road A"


def test_ground_point_prevents_tall_vehicle_false_violations():
    """Method 1: tall vehicle whose upper body/bbox_center occludes the centerline must not
    be falsely flagged as lane_encroachment or wrong_way while its ground_point_xy stays in-lane.
    """
    road_b_scene = SceneConfig.from_dict({
        "scene_id": "tall_veh_scene",
        "version": 1,
        "source_id": "live",
        "reference_size": [1000, 1000],
        "reference_frame_ms": 0,
        "intersection_polygon": [],
        "roads": {
            "B": {
                "name": "Đường B",
                "signal_group": "B",
                "center_boundary": [[0, 500], [1000, 500]],
                "direction_regions": [
                    {
                        "id": "B2",
                        "name": "Làn B2 (phải sang trái)",
                        "polygon": [[0, 380], [1000, 380], [1000, 500], [0, 500]],
                        "allowed_direction": [-1, 0],
                    },
                    {
                        "id": "B1",
                        "name": "Làn B1 (trái sang phải)",
                        "polygon": [[0, 500], [1000, 500], [1000, 620], [0, 620]],
                        "allowed_direction": [1, 0],
                    },
                ],
                "stop_lines": [],
            }
        },
    })

    engine = RuleEngine(
        scene=road_b_scene,
        timeline=None,
        rule_run_id="gp_tall_veh",
        wrong_way_min_frames=2,
        wrong_way_min_displacement_px=16.0,
        wrong_way_angle_threshold_deg=115.0,
        wrong_way_max_gap_ms=2000,
        wrong_way_center_fallback=False,
        wrong_way_region_hysteresis_px=2.0,
        wrong_way_min_center_displacement_px=14.0,
        wrong_way_max_stationary_iou=0.82,
        wrong_way_instant_displacement_px=18.0,
        wrong_way_use_bbox_center=False,
        lane_min_frames=2,
        lane_buffer_distance_px=5.0,
        lane_max_gap_ms=2000,
        lane_center_fallback=False,
        lane_min_center_displacement_px=12.0,
        lane_max_stationary_iou=0.84,
        lane_use_bbox_center=False,
        lane_instant_crossing_buffer_px=5.0,
    )

    # 1) Tall bus moving legally right in B1 (y in [500, 620]):
    #    ground_point y2=570 is well inside B1, while bbox_center cy=480 is 20px inside B2!
    for idx, x in enumerate((50, 90, 130, 170, 210)):
        events = engine.process_frame(TrackFrame("CAM_01", idx, idx * 100, [1000, 1000], [
            TrackObservation(
                track_id=1,
                vehicle_type="bus",
                bbox_xyxy=[x, 390, x + 120, 570],
                ground_point_xy=[x + 60, 570],
            ),
        ]))
        assert events == [], f"Tall legal bus must not trigger violations at frame {idx}: {events}"

    # 2) Tall truck whose ground_point grazes just outside outer curb (y2=625 > 620)
    #    while bbox_center cy=480 falls inside B2: center_fallback=False must NOT report B2 wrong_way!
    for idx, x in enumerate((50, 95, 140, 185)):
        events = engine.process_frame(TrackFrame("CAM_01", 10 + idx, (10 + idx) * 100, [1000, 1000], [
            TrackObservation(
                track_id=2,
                vehicle_type="truck",
                bbox_xyxy=[x, 335, x + 120, 625],
                ground_point_xy=[x + 60, 625],
            ),
        ]))
        assert events == [], f"Curb-grazing tall truck must not fall back into B2: {events}"

    # 3) Vehicle genuinely crosses centerline with its ground_point_xy into B2 while heading right -> fires!
    fired = []
    for idx, (x, y2) in enumerate(((100, 540), (140, 480), (185, 470))):
        fired.extend(engine.process_frame(TrackFrame("CAM_01", 20 + idx, (20 + idx) * 100, [1000, 1000], [
            TrackObservation(
                track_id=3,
                vehicle_type="car",
                bbox_xyxy=[x - 40, y2 - 60, x + 40, y2],
                ground_point_xy=[x, y2],
            ),
        ])))
    fired_types = {e.rule_type for e in fired}
    assert "lane_encroachment" in fired_types
    assert "wrong_way" in fired_types

    # 4) Parked car near centerline with bottom-edge jitter (IoU >= 0.85) -> 0 violations
    for idx, y2 in enumerate((506, 494, 505, 493)):
        events = engine.process_frame(TrackFrame("CAM_01", 30 + idx, (30 + idx) * 100, [1000, 1000], [
            TrackObservation(
                track_id=4,
                vehicle_type="car",
                bbox_xyxy=[300, 380, 380, y2],
                ground_point_xy=[340, y2],
            ),
        ]))
        assert events == [], f"Stationary bottom-edge jitter must not trigger violation: {events}"


