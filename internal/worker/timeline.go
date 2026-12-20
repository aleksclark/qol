package worker

import (
	"iter"
	"time"

	qol "github.com/aleksclark/qol"
)

const (
	DefaultPlayoutDelay   = time.Second
	DefaultMaxPace        = 1.3
	DefaultCatchUpWindow  = 5 * time.Second
	DefaultMinGap         = 0
	silenceChunkMaxBytes  = 64 * 1024
	synthesisBytesPerTick = 2
)

type Timeline struct {
	Delay         time.Duration
	MaxPace       float64
	CatchUpWindow time.Duration
	MinGap        time.Duration
}

type playoutSlot struct {
	start   qol.MediaTime
	silence time.Duration
	pace    float64
}

func DefaultTimeline() Timeline {
	return Timeline{Delay: DefaultPlayoutDelay, MaxPace: DefaultMaxPace, CatchUpWindow: DefaultCatchUpWindow, MinGap: DefaultMinGap}
}

func (t Timeline) plan(cursor qol.MediaTime, span qol.Span) playoutSlot {
	earliest := span.End + qol.MediaTime(max(t.Delay, 0))
	next := cursor
	if cursor > 0 {
		next += qol.MediaTime(max(t.MinGap, 0))
	}
	slot := playoutSlot{start: max(next, earliest), pace: 1}
	slot.silence = time.Duration(slot.start - cursor)
	if backlog := time.Duration(next - earliest); backlog > 0 && t.MaxPace > 1 {
		window := t.CatchUpWindow
		if window <= 0 {
			window = DefaultCatchUpWindow
		}
		slot.pace = 1 + min(float64(backlog)/float64(window), 1)*(t.MaxPace-1)
	}
	return slot
}

// PlannedSpeechSilence yields the stage's media-position advances for one slot.
func PlannedSpeechSilence(duration time.Duration) iter.Seq[[]byte] {
	return func(yield func([]byte) bool) {
		samples := duration/time.Second*SynthesisSampleRate + duration%time.Second*SynthesisSampleRate/time.Second
		for remaining := int64(samples) * synthesisBytesPerTick; remaining > 0; {
			size := min(remaining, silenceChunkMaxBytes)
			if !yield(make([]byte, size)) {
				return
			}
			remaining -= size
		}
	}
}

func pcmDuration(bytes int, sampleRate int) time.Duration {
	return time.Duration(int64(bytes/synthesisBytesPerTick) * int64(time.Second) / int64(sampleRate))
}
