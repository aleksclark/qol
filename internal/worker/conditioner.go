package worker

import "time"

// SpeechConditioner converts one processor request's wire chunks to stage PCM.
// The request boundary releases the hold even when the sentence stays open.
type SpeechConditioner struct {
	held                []byte
	leading, open, trim bool
	fade                int
}

// NewSpeechConditioner starts a request. Leading is true for a new sentence or
// a continuation of an open sentence that has not yet produced audible PCM.
func NewSpeechConditioner(options SpeechOptions, leading, open bool) *SpeechConditioner {
	return &SpeechConditioner{leading: leading, open: open, trim: options.TrimSilence, fade: int(options.Fade * SynthesisSampleRate / time.Second)}
}

// Leading reports whether the next open continuation still needs a leading edge.
func (c *SpeechConditioner) Leading() bool { return c.leading }

// Push consumes a wire block (possibly an empty EOS) and returns owned PCM.
func (c *SpeechConditioner) Push(block []byte, end bool) []byte {
	c.held = append(c.held, block...)
	var data []byte
	if end {
		data, c.held = c.held, nil
	} else {
		ready := len(c.held) - holdBytes
		if ready <= 0 || !audible(block) {
			return nil
		}
		// Detach the small tail, so downstream can retain data unchanged.
		data, c.held = c.held[:ready:ready], append([]byte(nil), c.held[ready:]...)
	}
	const margin = int(trimMargin * SynthesisSampleRate / time.Second)
	if c.leading {
		if audible(data) {
			if c.trim {
				data = trimLeading(data, margin)
			}
			fadeIn(data, c.fade)
			c.leading = false
		} else if c.trim {
			return nil
		}
	}
	if end && !c.open {
		if c.trim {
			data = trimTrailing(data, margin)
		}
		fadeOut(data, c.fade)
	}
	return data
}
