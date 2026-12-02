package evaluation_test

import (
	"testing"
	"time"

	"github.com/aleksclark/qol/internal/evaluation"
)

func TestPlaybackCountsSpeechThatRunsDryAndCatchesUpInPauses(t *testing.T) {
	speech := func(arrival time.Duration) evaluation.PlaybackChunk {
		return evaluation.PlaybackChunk{Arrival: arrival, Samples: []int16{1, 1, 1, 1, 1, 1, 1, 1, 1, 1}}
	}
	pause := func(arrival time.Duration) evaluation.PlaybackChunk {
		return evaluation.PlaybackChunk{Arrival: arrival, Samples: make([]int16, 10)}
	}
	chunks := []evaluation.PlaybackChunk{
		pause(0),
		speech(500 * time.Millisecond),
		speech(2500 * time.Millisecond),
		pause(2600 * time.Millisecond),
		speech(5 * time.Second),
		speech(5 * time.Second),
	}
	got := evaluation.SimulatePlayback(chunks, 10)
	want := evaluation.Playback{Stalls: 1, StallTime: 500 * time.Millisecond, PausesAdded: time.Second, Drift: time.Second}
	if got != want {
		t.Fatalf("want %+v, got %+v", want, got)
	}
}
