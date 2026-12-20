package evaluation

import "time"

type PlaybackChunk struct {
	Arrival time.Duration
	Samples []int16
}

type Playback struct {
	Stalls      int
	StallTime   time.Duration
	PausesAdded time.Duration
	Drift       time.Duration
}

// PlaybackClock is the incremental form of SimulatePlayback. Its zero value
// starts at the source epoch. Silent events advance media, not the listener.
type PlaybackClock struct {
	totals             Playback
	position, playhead time.Duration
	speaking           bool
}

// PlaybackStep describes one chunk. Start is meaningful only for non-silent PCM.
type PlaybackStep struct {
	Position, Start, Stall, AddedPause time.Duration
	Silent                             bool
}

// Advance places one chunk at a positive sample rate on the simulated clock.
func (c *PlaybackClock) Advance(chunk PlaybackChunk, rate int) PlaybackStep {
	step := PlaybackStep{Position: c.position, Silent: silent(chunk.Samples)}
	length := time.Duration(len(chunk.Samples)) * time.Second / time.Duration(rate)
	if !step.Silent {
		ready := max(c.position, c.playhead)
		if late := chunk.Arrival - ready; late > 0 {
			if c.speaking && c.playhead >= c.position {
				step.Stall = late
				c.totals.Stalls++
				c.totals.StallTime += late
			} else {
				step.AddedPause = late
				c.totals.PausesAdded += late
			}
			ready = chunk.Arrival
		}
		step.Start, c.playhead = ready, ready+length
	}
	c.position += length
	c.speaking = !step.Silent
	c.totals.Drift = max(0, c.playhead-c.position)
	return step
}

// End is the rendered duration, including any remaining planned silence.
func (c *PlaybackClock) End() time.Duration { return max(c.playhead, c.position) }

// Totals returns the playback statistics through the latest chunk.
func (c *PlaybackClock) Totals() Playback { return c.totals }

func SimulatePlayback(chunks []PlaybackChunk, rate int) Playback {
	var clock PlaybackClock
	if rate > 0 {
		for _, chunk := range chunks {
			clock.Advance(chunk, rate)
		}
	}
	return clock.Totals()
}

func silent(samples []int16) bool {
	for _, sample := range samples {
		if sample != 0 {
			return false
		}
	}
	return true
}
