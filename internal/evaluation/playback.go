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

func SimulatePlayback(chunks []PlaybackChunk, rate int) Playback {
	var result Playback
	if rate <= 0 {
		return result
	}
	var position, playhead time.Duration
	speaking := false
	for _, chunk := range chunks {
		length := time.Duration(len(chunk.Samples)) * time.Second / time.Duration(rate)
		if silent(chunk.Samples) {
			position += length
			speaking = false
			continue
		}
		ready := max(position, playhead)
		if late := chunk.Arrival - ready; late > 0 {
			if speaking && playhead >= position {
				result.Stalls++
				result.StallTime += late
			} else {
				result.PausesAdded += late
			}
			ready = chunk.Arrival
		}
		playhead = ready + length
		position += length
		speaking = true
	}
	result.Drift = max(0, playhead-position)
	return result
}

func silent(samples []int16) bool {
	for _, sample := range samples {
		if sample != 0 {
			return false
		}
	}
	return true
}
