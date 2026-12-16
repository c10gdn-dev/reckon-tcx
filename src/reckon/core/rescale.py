"""The transform: rescale a TCX distance stream to a known total.

Pure. No I/O, no clock, no network. Given bytes and a target distance it returns
bytes and the numbers that describe what it did.

Distance and speed values are multiplied by a single factor. Nothing else is
touched — in particular every time-bearing element round-trips byte-identical,
which is the invariant `test_rescale.py` pins down.
"""

import math
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import StrEnum

from reckon.core import tcx
from reckon.core.errors import MissingTarget, ToleranceExceeded

# How far the factor may fall either side of 1 — see the guard in `rescale_tcx`.
# The two directions mean different things, but both are bounded.
#
# A factor below 1 means the GPS stream over-measured, which is ordinary jitter.
# The corpus has one real walk at 0.723: a short meandering route with 91.6% GPS
# coverage and the highest wiggle measured, so genuinely noisy rather than
# broken. An earlier symmetric 0.2 refused it, which was a false refusal on the
# activity with the most to correct. 0.4 admits it with headroom while still
# catching a target that is wrong by an order of magnitude, such as metres
# supplied where kilometres were meant.
#
# **Symmetric, despite what four documents said until 2026-09-13.** It bounds the
# factor on both sides — `lower = 1 - tolerance`, `upper = 1 + tolerance`. It was
# genuinely one-sided until 2026-09-05, when the corroboration rule meant a
# file-derived factor above 1.005 no longer always became partial GPS, leaving a
# complete track with an absurd lap total nothing to catch it. Anyone
# "restoring the documented asymmetry" reopens that hole.
DEFAULT_TOLERANCE = 0.4

# How much of an activity's elapsed time must carry a position fix before the
# stream is trusted as a measurement of the whole route.
#
# **Recalibrated 2026-09-13; the original justification has been falsified by the
# corpus that was supposed to support it.** It read: "nine complete tracks
# measure 89.2%-99.4%, the one that lost lock measures 71.7%, and no real file
# has yet been observed between 72% and 89%, so the exact threshold is a
# judgement inside an unobserved gap." Across 26 files the corrected tracks now
# run **85.1% to 100.0%** — `6436069663605072632` sits at 85.1% and is corrected
# at 0.7841 — so the gap is occupied and the clearance is five points, not
# seventeen.
#
# The threshold is unchanged, because 85.1% is a file that *should* be corrected
# and 71.7% is one that should not, and 0.80 still separates them. What is gone
# is the comfort: this is now a judgement with one real file five points above
# it, and the next file below 85% is the one to look at hard.
MIN_GPS_COVERAGE = 0.80

# A factor above this means the GPS stream measured *less* than the activity's
# own total. GPS jitter is strictly additive — every wobble lengthens the path,
# none shortens it — so a complete track cannot come in short. When the target
# was taken from the file, that is evidence of missing track rather than of
# noise. The margin above 1.0 absorbs rounding in the two recorded totals.
#
# **"Every complete track falls below 1.0" was falsified on 2026-09-21** by a
# 7.1 km run: 100% coverage, no gap over 5 s, and an implied factor of 1.0207.
# The claim held for twenty-seven files. What was missing was the first 50 s,
# which the watch never wrote — 1.89% of the activity, far under
# MAX_UNRECORDED_FRACTION, yet 144 m of a 144 m shortfall. The constant was
# right and its corroboration was too coarse; see MIN_SHORTFALL_EXPLAINED, which
# now catches that file. Do not read a complete track as a guarantee of a
# factor below 1.
#
# The old figures — "all nine complete tracks, the highest 0.9943" — do not
# reproduce (2026-09-17), because "complete" was never defined. Read strictly as
# gps_coverage == 100%, twenty-nine files give eleven such tracks and the highest
# factor below the bound is 0.9898; 0.9943 belongs to a file whose coverage is not
# 100%. Stated with the definition attached so the next re-read can check it.
MAX_CREDIBLE_FACTOR = 1.005

# Share of an activity's elapsed time that may fall between trackpoints before
# the result says so. Distance survives a gap — the stream chords straight across
# it — so this warns and never refuses.
#
# The void it was justified inside has been occupied twice over. The comment read
# "nothing has been seen between 1.2% and 47.5%", which was true of twenty files.
# Four files now exceed 5% — 9.2%, 9.3%, 32.9% and 47.5% — so the threshold no
# longer separates a cluster from a lone outlier, and the 32.9% one (added 2026-12-16,
# eleven gaps, the longest 427 s) sits in the middle of what was once empty. It
# warns on all four, which is correct: those are real breaks in recording, which
# is what this exists to find.
#
# What is gone is the order-of-magnitude clearance either side. 5% now has files
# 4 points above it and the benign cases a few points below, so it is an
# ordinary judgement rather than a wide one. It still never refuses — the stream
# chords across a gap, so distance survives and only shape is lost. The 427 s
# file is the proof rather than the exception: its factor is 0.9421, so the
# correction scales *down*, which no amount of chording can make unsafe.
MAX_GAP_FRACTION = 0.05

# How much of an activity's own duration may fall outside the recorded track
# before the track counts as incomplete.
#
# A separate constant from MAX_GAP_FRACTION despite the equal value, because the
# two measure different failures and only one of them costs distance: a gap in
# the middle is chorded across, while time before the first trackpoint is simply
# absent from the stream. They are free to diverge.
#
# Measured, like the gap threshold. Twenty-six of the twenty-nine corpus files
# leave 3.0% or less unrecorded, most of them under 1%, and the largest of those
# exceptions are 12.1% and 25.0% — files whose track really does start late. A
# watch that takes a minute to find the sky on an hour-long run lands at 1.7%, so
# the bound has to sit above the ordinary acquisition delay the README describes
# and below a genuinely missing kilometre.
#
# **The margin is 0.3 points, not 9, and always was** — a third file sits at 4.69%
# and PLAN.md has recorded it since the bound was set, reading it as proof the
# headroom is real rather than assumed. Both readings are fair; keep them
# together. It is a threshold that, unlike the gap check, *refuses*, and it does
# not refuse that file only because this measure bites solely when the factor is
# already above MAX_CREDIBLE_FACTOR — and that file's factor is 0.9493. A file at
# 4.7% with a high factor would be refused on a margin this thin, so the next one
# to land near 5% is a reason to re-measure rather than to trust the constant.
MAX_UNRECORDED_FRACTION = 0.05

# Share of a scale-up the unrecorded lead must plausibly account for before the
# file counts as missing route rather than as chords cutting corners.
#
# The seventh instance of this codebase's recurring fork, and split for the same
# reason as the other six. `MAX_UNRECORDED_FRACTION` asks "is the track complete
# enough", a property of the track alone. This asks "does the missing part
# account for the discrepancy", a relation between the track and the target.
# Folding them together is what let a 50-second acquisition delay hide 144 m:
# 1.89% of a 44-minute run is nowhere near the 5% bound, yet at the run's own
# pace those seconds cover 93% of the shortfall.
#
# Why a share and not "any lead at all": chords are shorter than arcs, so a
# complete track genuinely can measure short — a real 14 km run came in 0.57%
# below its own total with no acquisition delay and nothing missing. That file
# must still be corrected, and it has no lead to explain anything with. A file
# with two seconds of lead and a large shortfall must be corrected too, which a
# bare "lead > 0" test would refuse.
#
# Measured on the only three files that can reach the guard — a factor above
# MAX_CREDIBLE_FACTOR is rare. They answer 0.00 (a mid-route dropout, no lead at
# all, caught by the coverage check instead), 0.93 and 1.38. **A judgement
# inside a void with three points in it**, which is exactly the claim this
# project has twice watched die, so expect to move it. `reckon analyse
# --thresholds` does not report this one: it is a relation, not a per-file
# measurement, and has nowhere to sit in that table.
MIN_SHORTFALL_EXPLAINED = 0.5

# Number of decimal places kept when writing a scaled value back. Distances are
# metres and speeds are m/s; seven places is far beyond the precision of either
# measurement, so this only exists to stop float repr from writing 17 digits.
_PRECISION = 7


class SkipReason(StrEnum):
    """Why an activity was left unscaled.

    Structured rather than prose because phase 5 has to route on it: every one of
    these is a deterministic pass-through, never a transient fault, and none of
    them is a reason to withhold the upload.
    """

    NO_GPS = "no_gps"
    NO_DISTANCE_STREAM = "no_distance_stream"
    PARTIAL_GPS = "partial_gps"


@dataclass(frozen=True)
class Skip:
    """One activity that was left exactly as it was found, and why."""

    activity: str
    reason: SkipReason
    detail: str


class ToleranceAction(StrEnum):
    """What to do when the factor is further from 1 than the caller allowed."""

    ABORT = "abort"
    CLAMP = "clamp"
    PROCEED = "proceed"


# Distance-derived speeds. Matching on tag name across the activity subtree
# cannot touch a timestamp by construction, which is the point.
#
# `DistanceMeters` is deliberately absent: the two places it occurs mean
# different things and take different factors. `Trackpoint/DistanceMeters` is the
# GPS stream being corrected; `Lap/DistanceMeters` is Fitbit's own total, i.e.
# the target itself. Scaling the target by the factor derived *from* it destroys
# the ground truth and makes the transform non-idempotent — a second run would
# shrink the file again. `_scale` handles the two separately.
_SCALED_SPEED_TAGS = frozenset(
    {
        tcx.qn(tcx.TCX_NS, "MaximumSpeed"),
        tcx.qn(tcx.AX_NS, "Speed"),
        tcx.qn(tcx.AX_NS, "AvgSpeed"),
    }
)


@dataclass(frozen=True)
class RescaleResult:
    """The rescaled document plus everything a caller needs to report on it."""

    data: bytes
    gps_total_m: float
    target_m: float | None
    factor: float
    trackpoint_count: int
    warnings: tuple[str, ...]
    modified: bool
    skips: tuple[Skip, ...] = ()

    @property
    def result_total_m(self) -> float:
        """The distance total the output file now carries."""
        return self.gps_total_m * self.factor


def rescale_tcx(
    tcx_bytes: bytes,
    target_distance_m: float | None = None,
    *,
    tolerance: float = DEFAULT_TOLERANCE,
    on_tolerance: ToleranceAction = ToleranceAction.ABORT,
    min_gps_coverage: float = MIN_GPS_COVERAGE,
    max_gap_fraction: float = MAX_GAP_FRACTION,
) -> RescaleResult:
    """Rescale the distance stream in `tcx_bytes` so its total is `target_distance_m`.

    When `target_distance_m` is None the target is taken from the file's own
    `Lap/DistanceMeters` — Fitbit's stride-fused total, which the calibration
    corpus shows is what Google Health displays. Pass a number to override it.

    Activities with no GPS, and activities with no distance stream, are left
    exactly as they were rather than having one fabricated for them. That case
    resolves before any target is needed, so a file with nothing to scale — a
    yoga session, say — round-trips byte-identically whether or not a target was
    supplied or could be found.
    """
    if target_distance_m is not None and (
        not math.isfinite(target_distance_m) or target_distance_m <= 0
    ):
        raise ValueError(
            f"target distance must be a positive number of metres, got {target_distance_m!r}"
        )

    root = tcx.parse(tcx_bytes)
    warnings: list[str] = []
    skips: list[Skip] = []
    scalable: list[ET.Element] = []
    gps_total = 0.0
    stream_totals: dict[int, float] = {}
    trackpoint_count = 0

    for activity in tcx.activities(root):
        name = tcx.label(activity)
        # Counted for every activity, scaled or skipped: this is what the file
        # holds, not what the transform touched, and it is what gets reported.
        final, non_monotonic, count = _distance_stream(activity)
        trackpoint_count += count
        if not tcx.has_position(activity):
            # Not "(indoor?)", which it said until 2026-09-10. A walk to a
            # station followed by a train journey came back with no positions at
            # all across 373 trackpoints, entirely outdoors. Whether the watch
            # never acquired a fix or acquired one and discarded it cannot be
            # told from the file. Guessing at the cause in a warning is how a
            # reader learns the wrong thing from a tool that does not know.
            _skip(skips, warnings, name, SkipReason.NO_GPS, "no GPS positions recorded")
            continue
        if final is None:
            _skip(
                skips, warnings, name, SkipReason.NO_DISTANCE_STREAM, "no Trackpoint/DistanceMeters"
            )
            continue
        coverage = tcx.gps_coverage(activity)
        if coverage < min_gps_coverage:
            # The stream describes less ground than was actually covered, so
            # scaling it would spread the missing distance over the part of the
            # route that *was* recorded. Refuse regardless of how plausible the
            # resulting factor looks.
            _skip(
                skips,
                warnings,
                name,
                SkipReason.PARTIAL_GPS,
                f"GPS covers only {coverage:.1%} of the elapsed time "
                f"(needs {min_gps_coverage:.0%}); the distance stream is incomplete",
            )
            continue
        if non_monotonic:
            # Multiplication preserves monotonicity, so this is worth saying but
            # not worth stopping for.
            warnings.append(f"activity {name}: distance stream is not monotonic")

        gaps = tcx.recording_gaps(activity)
        if gaps.fraction > max_gap_fraction:
            # Not a skip. `gps_coverage` asks whether trackpoints carried a fix;
            # this asks whether there were trackpoints at all, and the answers
            # differ — a file can be 100% covered and half unrecorded. Distance
            # is intact either way, so the route's shape is what degrades, and
            # the caller is told rather than overruled.
            warnings.append(
                f"activity {name}: {gaps.fraction * 100:.0f}% of elapsed time has no "
                f"trackpoint ({gaps.count} gaps, longest {gaps.largest_s:.0f}s); the "
                f"distance is intact but the route is chorded across them"
            )
        scalable.append(activity)
        stream_totals[id(activity)] = final
        gps_total += final

    if not scalable:
        warnings.append("no activity carries a usable GPS distance stream; returned unchanged")
        return _unchanged(tcx_bytes, target_distance_m, trackpoint_count, warnings, skips)
    if gps_total == 0.0:
        warnings.append("GPS distance total is zero; returned unchanged")
        return _unchanged(tcx_bytes, target_distance_m, trackpoint_count, warnings, skips)

    lap_totals = {id(a): tcx.lap_distance_total(a) for a in scalable}
    from_file = target_distance_m is None
    if from_file:
        target_distance_m = _target_from_file(scalable, lap_totals)

    factor = target_distance_m / gps_total
    # Two independent reasons to call a track incomplete, and they catch
    # different files: the mid-route dropout at 1.3295 has no lead at all, and
    # the late start at 1.0207 is complete by every property-of-the-track test.
    shortfall = target_distance_m - gps_total
    incomplete = [
        a
        for a in scalable
        if not _fully_recorded(a)
        or _lead_share(a, stream_totals[id(a)], shortfall) >= MIN_SHORTFALL_EXPLAINED
    ]
    if from_file and factor > MAX_CREDIBLE_FACTOR and incomplete:
        # The file's own total exceeding the GPS sum *can* mean part of the route
        # went unrecorded — a dropout too brief for the coverage check to catch.
        # It can also mean nothing of the kind, which is why `incomplete` is
        # required as well.
        #
        # The original reasoning was that jitter is strictly additive and so a
        # complete track can only ever measure long. That is half the mechanism.
        # The stream is the sum of straight lines between fixes, so it also
        # *under*-measures every curve, and on a fast run with a fix every few
        # metres that can exceed the jitter running the other way. A real 14 km
        # run measured 0.57% short with every trackpoint carrying a fix, no
        # acquisition delay and a single five-second gap during which the runner
        # moved 1.2 m. Nothing was missing; chords are simply shorter than arcs.
        #
        # So the factor alone is not evidence. It is evidence when the track also
        # shows somewhere the route could have gone missing.
        detail = (
            f"the file's own total exceeds the GPS distance by {(factor - 1) * 100:.1f}%, "
            f"and {_why_incomplete(incomplete[0], stream_totals, shortfall)}; "
            f"part of the route is missing"
        )
        for activity in incomplete:
            _skip(skips, warnings, tcx.label(activity), SkipReason.PARTIAL_GPS, detail)
        warnings.append("no activity carries a usable GPS distance stream; returned unchanged")
        return _unchanged(tcx_bytes, target_distance_m, trackpoint_count, warnings, skips)

    # The guard is asymmetric because the two directions are different failures.
    # Below 1 the stream over-measured: ordinary GPS jitter, observed as far down
    # as 0.723 on a real walk, so the bound is loose.
    #
    # Above 1 the stream under-measured. A little of that is ordinary — chords
    # are shorter than the arcs they cut — and a lot of it, on a track showing
    # somewhere the route could have gone missing, is partial GPS and was handled
    # above. What is left is a target that cannot be right, and it is bounded the
    # same way whatever its source.
    #
    # This applied only to explicit targets until 2026-09-05, because every
    # file-derived factor above 1.005 became partial GPS. Once that needed
    # corroboration, a complete track with an absurd lap total had nothing left
    # to catch it, and would have been "corrected" by whatever factor it implied.
    lower = 1.0 - tolerance
    upper = 1.0 + tolerance
    too_low = factor < lower
    too_high = factor > upper
    if too_low or too_high:
        if on_tolerance is ToleranceAction.ABORT:
            raise ToleranceExceeded(factor, gps_total, target_distance_m, tolerance)
        if on_tolerance is ToleranceAction.CLAMP:
            clamped = lower if too_low else upper
            warnings.append(f"factor {factor:.4f} outside tolerance, clamped to {clamped:.4f}")
            factor = clamped
        else:
            warnings.append(f"factor {factor:.4f} outside tolerance {tolerance:.4f}, proceeding")

    for activity in scalable:
        _scale(activity, factor, _lap_factor(activity, target_distance_m, lap_totals))

    return RescaleResult(
        data=tcx.serialise(root),
        gps_total_m=gps_total,
        target_m=target_distance_m,
        factor=factor,
        trackpoint_count=trackpoint_count,
        warnings=tuple(warnings),
        modified=True,
        skips=tuple(skips),
    )


def _target_from_file(scalable: list[ET.Element], lap_totals: dict[int, float | None]) -> float:
    """Fitbit's own total for the activities being scaled, or raise `MissingTarget`."""
    total = 0.0
    found = False
    for activity in scalable:
        lap_total = lap_totals[id(activity)]
        if lap_total is not None:
            total += lap_total
            found = True
    if not found or total <= 0:
        raise MissingTarget(
            "no target distance given and the file carries no usable "
            "Lap/DistanceMeters to take one from; pass an explicit distance"
        )
    return total


def _distance_stream(activity: ET.Element) -> tuple[float | None, bool, int]:
    """Final cumulative distance, whether it ever went backwards, trackpoint count."""
    final: float | None = None
    previous: float | None = None
    non_monotonic = False
    count = 0
    for point in tcx.trackpoints(activity):
        count += 1
        element = point.find(tcx.DISTANCE_METERS)
        if element is None:
            continue
        value = tcx.read_float(element)
        if previous is not None and value < previous:
            non_monotonic = True
        previous = value
        final = value
    return final, non_monotonic, count


def _lap_factor(
    activity: ET.Element, target_m: float, lap_totals: dict[int, float | None]
) -> float:
    """What to multiply `Lap/DistanceMeters` by so the laps sum to the target.

    Exactly 1.0 whenever the target came from the file, which is the common case:
    Fitbit's own total is already correct and must survive untouched.
    """
    lap_total = lap_totals[id(activity)]
    if not lap_total:
        return 1.0
    share = target_m * (lap_total / sum(t for t in lap_totals.values() if t))
    return share / lap_total


def _scale(activity: ET.Element, factor: float, lap_factor: float) -> None:
    # Lap totals are Fitbit's figure, not GPS, so they take their own factor —
    # 1.0 when the target came from them.
    for lap in activity.iter(tcx.LAP):
        element = lap.find(tcx.DISTANCE_METERS)
        if element is not None:
            element.text = _format(tcx.read_float(element) * lap_factor)
    for point in tcx.trackpoints(activity):
        element = point.find(tcx.DISTANCE_METERS)
        if element is not None:
            element.text = _format(tcx.read_float(element) * factor)
    for element in activity.iter():
        if element.tag in _SCALED_SPEED_TAGS:
            element.text = _format(tcx.read_float(element) * factor)


def _format(value: float) -> str:
    """Write a float without trailing noise: 10201.0 -> '10201', not '10201.000000001'."""
    return f"{value:.{_PRECISION}f}".rstrip("0").rstrip(".")


def _why_incomplete(
    activity: ET.Element, stream_totals: dict[int, float], shortfall_m: float
) -> str:
    """Which of the four checks found the hole, for the refusal message.

    Named rather than summarised as "not fully recorded", because they mean
    different things to whoever reads the warning: a dropout is the watch losing
    the sky mid-route, a gap is it not writing at all, a late start is the route
    beginning before the recording did, and the fourth is a late start too short
    to trip the third while still accounting for the missing distance.
    """
    unrecorded = tcx.unrecorded_time(activity)
    if unrecorded.fraction > MAX_UNRECORDED_FRACTION:
        return (
            f"{unrecorded.fraction:.0%} of the activity has no track at all "
            f"({unrecorded.lead_s:.0f}s of it before the first trackpoint)"
        )
    if tcx.gps_coverage(activity) < 1.0:
        return "the track is not fully recorded"
    gaps = tcx.recording_gaps(activity)
    if gaps.fraction > MAX_GAP_FRACTION:
        return f"{gaps.fraction:.0%} of the elapsed time has no trackpoint"
    share = _lead_share(activity, stream_totals[id(activity)], shortfall_m)
    return (
        f"the {unrecorded.total_s:.0f}s before the first trackpoint accounts for "
        f"{share:.0%} of the missing distance at this activity's own pace"
    )


def _lead_share(activity: ET.Element, stream_total_m: float, shortfall_m: float) -> float:
    """How much of a scale-up the unrecorded time could have covered, as a share.

    The activity's own mean pace over the stretch it *did* record, applied to the
    stretch it did not. Deliberately the recorded pace rather than any assumed
    one: a walk and a sprint lose very different distances to the same ten
    seconds, and the file already says which this was.

    Zero when there is nothing to explain or nothing to explain it with, so the
    caller needs no special cases: a complete track measuring short through
    chords alone scores 0.0 and is corrected, which is the behaviour the 14 km
    run in `MIN_SHORTFALL_EXPLAINED` pins down.
    """
    if shortfall_m <= 0:
        return 0.0
    unrecorded = tcx.unrecorded_time(activity)
    recorded_s = unrecorded.activity_s - unrecorded.total_s
    if unrecorded.total_s <= 0 or recorded_s <= 0:
        return 0.0
    return unrecorded.total_s * (stream_total_m / recorded_s) / shortfall_m


def _fully_recorded(activity: ET.Element) -> bool:
    """True when nothing about the track suggests a stretch of route is missing.

    Three independent ways a route can go unrecorded, and all three are checked
    because none of them sees the others:

    - a trackpoint written without a fix, which `gps_coverage` measures;
    - no trackpoint written at all between two others, which `recording_gaps`
      measures;
    - the track not spanning the activity, which only `unrecorded_time` measures,
      because the other two are bounded by the track itself.

    A file can be 100% covered, gap-free, and still be missing its first
    kilometre. One real 9.5 km run was exactly that.
    """
    return (
        tcx.gps_coverage(activity) >= 1.0
        and tcx.recording_gaps(activity).fraction <= MAX_GAP_FRACTION
        and tcx.unrecorded_time(activity).fraction <= MAX_UNRECORDED_FRACTION
    )


def _skip(
    skips: list[Skip], warnings: list[str], name: str, reason: SkipReason, detail: str
) -> None:
    skips.append(Skip(activity=name, reason=reason, detail=detail))
    warnings.append(f"activity {name}: {detail}, left unchanged")


def _unchanged(
    tcx_bytes: bytes,
    target_m: float | None,
    trackpoint_count: int,
    warnings: list[str],
    skips: list[Skip],
) -> RescaleResult:
    """Hand back the original bytes untouched, not a re-serialisation of them."""
    return RescaleResult(
        data=tcx_bytes,
        gps_total_m=0.0,
        target_m=target_m,
        factor=1.0,
        trackpoint_count=trackpoint_count,
        warnings=tuple(warnings),
        modified=False,
        skips=tuple(skips),
    )
