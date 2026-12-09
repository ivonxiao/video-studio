"""Allocate output time for complete dialogue while retaining source shot order."""
from . import speech_fit


TURN_PAUSE = .15
TAIL_PAUSE = .25


def required_seconds(cues, locale):
    if not cues:
        return 0
    return (sum(speech_fit.estimate_seconds(locale,cue["text"]) for cue in cues)
            + (len(cues)-1)*TURN_PAUSE + TAIL_PAUSE)


def schedule(cues, locale, start, end, duration):
    # Each interval pairs its source endpoint with a minimum output duration.
    # A cue that straddles a generation boundary still gets its full reading time.
    intervals=[]
    cursor=start
    for index,cue in enumerate(cues):
        left=max(cursor,min(end,cue["start"]))
        right=max(left,min(end,cue["end"]))
        if left>cursor or index:
            intervals.append((left,TURN_PAUSE if index else 0,None))
        intervals.append((right,speech_fit.estimate_seconds(locale,cue["text"]),index))
        cursor=right
    intervals.append((end,TAIL_PAUSE,None))

    minimum=sum(seconds for _,seconds,_ in intervals)
    scale=min(1,duration/minimum)
    slack=max(0,duration-minimum)
    weights=[]
    previous=start
    for until,seconds,_ in intervals:
        weights.append(max(0,(until-previous)*duration/(end-start)-seconds))
        previous=until
    if not any(weights):
        weights=[1]*len(intervals)
    total_weight=sum(weights)

    points=[(start,0.)]
    timings=[]
    cursor=0.
    for (until,minimum_seconds,index),weight in zip(intervals,weights):
        span=minimum_seconds*scale+slack*weight/total_weight
        if index is not None:
            cue=cues[index]
            timings.append(dict(at=round(cursor,3),finish_by=round(cursor+span,3),
                                screen_seconds=round(span,3),
                                characters_per_second=round(sum(c.isalnum() for c in cue["text"])/span,1) if span else 0,
                                crosses_cut=cue["start"]<start or cue["end"]>end))
        cursor+=span
        points.append((until,cursor))
    points[-1]=(end,duration)
    return points,timings


def output_time(points, seconds):
    if seconds<=points[0][0]:
        return 0.
    if seconds>=points[-1][0]:
        return points[-1][1]
    for (left,at),(right,finish) in zip(points,points[1:]):
        if left==seconds:
            return at
        if left<seconds<right:
            return at+(finish-at)*(seconds-left)/(right-left)
