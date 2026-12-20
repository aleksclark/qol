package main

import (
	"encoding/json"
	"math"
	"time"

	"github.com/aleksclark/qol/internal/evaluation"
	"github.com/aleksclark/qol/internal/worker"
)

const transportBytes = 64 << 10 // qol_processor.py:write_pcm

type phraseMetrics struct {
	Phrase                    int           `json:"phrase"`
	SourceStart               time.Duration `json:"source_start_ns"`
	SourceEnd                 time.Duration `json:"source_end_ns"`
	Onset                     *float64      `json:"audible_onset_s"`
	Offset                    *float64      `json:"audible_end_s"`
	Lag                       *float64      `json:"onset_lag_s"`
	Pause                     *float64      `json:"pause_s"`
	PauseError                *float64      `json:"pause_error_s"`
	Deficit                   *float64      `json:"first_second_deficit_s"`
	ConditionedDeficit        *float64      `json:"first_second_conditioned_deficit_s"`
	SecondStall               *float64      `json:"first_second_stall_s"`
	Stall                     float64       `json:"stall_s"`
	Emissions                 int           `json:"model_emissions"`
	firstArrival, firstSupply float64
	firstRelease              *float64
	releasedFrames            int
}
type metrics struct {
	Requests    int             `json:"requests"`
	Events      int             `json:"events"`
	Stalls      int             `json:"stalls"`
	Stall       float64         `json:"stall_s"`
	PausesAdded float64         `json:"pauses_added_s"`
	Drift       float64         `json:"drift_s"`
	End         float64         `json:"playout_end_s"`
	Phrases     []phraseMetrics `json:"phrases"`
}
type event struct {
	Request  int           `json:"request"`
	Phrase   int           `json:"phrase"`
	Emission *int          `json:"model_emission"`
	Kind     string        `json:"kind"`
	Arrival  time.Duration `json:"arrival_ns"`
	Position time.Duration `json:"media_start_ns"`
	Frames   int           `json:"frames"`
	Silent   bool          `json:"silent"`
	Start    *int64        `json:"play_start_frames"`
	Stall    float64       `json:"stall_s"`
	Pause    float64       `json:"pause_added_s"`
}
type renderer struct {
	clock   evaluation.PlaybackClock
	events  *json.Encoder
	wav     *wav
	metrics metrics
}

func frame(d time.Duration) int64     { return int64(math.Round(d.Seconds() * rate)) }
func seconds(s float64) time.Duration { return time.Duration(math.Round(s * 1e9)) }
func ptr[T any](v T) *T               { return &v }

func (r *renderer) emit(req request, kind string, emission *int, at float64, data []byte) error {
	if len(data) == 0 {
		return nil
	}
	samples := make([]int16, len(data)/2)
	first, last := -1, -1
	for i := range samples {
		v := int16(le.Uint16(data[2*i:]))
		samples[i] = v
		if v >= 104 || v <= -104 {
			if first < 0 {
				first = i
			}
			last = i
		}
	}
	chunk := evaluation.PlaybackChunk{Arrival: seconds(at), Samples: samples}
	s := r.clock.Advance(chunk, rate)
	e := event{Request: req.Index, Phrase: req.Phrase, Emission: emission, Kind: kind, Arrival: chunk.Arrival, Position: s.Position, Frames: len(samples), Silent: s.Silent, Stall: s.Stall.Seconds(), Pause: s.AddedPause.Seconds()}
	p := &r.metrics.Phrases[req.Phrase]
	p.Stall += e.Stall
	if p.Emissions == 1 && kind != "slot" {
		if p.firstRelease == nil {
			p.firstRelease = ptr(at)
		}
		p.releasedFrames += len(samples)
	}
	if !s.Silent {
		start := max(frame(s.Start), r.wav.frames)
		e.Start = &start
		if err := r.wav.appendAt(start, data); err != nil {
			return err
		}
		if first >= 0 {
			if p.Onset == nil {
				p.Onset = ptr(float64(start+int64(first)) / rate)
				p.Lag = ptr(*p.Onset - p.SourceStart.Seconds())
			}
			p.Offset = ptr(float64(start+int64(last)+1) / rate)
		}
	}
	if p.Emissions == 2 && emission != nil {
		*p.SecondStall += e.Stall
	}
	r.metrics.Events++
	return r.events.Encode(e)
}

func (r *renderer) play(d armData) error {
	r.metrics.Requests = len(d.requests)
	next := 0
	leading := true
	for i, req := range d.requests {
		slot := d.slots[i]
		if i == 0 || !d.requests[i-1].Open {
			leading = true
			r.metrics.Phrases = append(r.metrics.Phrases, phraseMetrics{Phrase: req.Phrase, SourceStart: slot.Start, SourceEnd: slot.End})
		}
		p := &r.metrics.Phrases[req.Phrase]
		p.SourceEnd = max(p.SourceEnd, slot.End)
		for pcm := range worker.PlannedSpeechSilence(slot.Silence) {
			if err := r.emit(req, "slot", nil, req.Started, pcm); err != nil {
				return err
			}
		}
		cond := worker.NewSpeechConditioner(worker.DefaultSpeechOptions(), leading, req.Open)
		ended := false
		for next < len(d.chunks) && d.chunks[next].Request == i {
			c := d.chunks[next]
			id := next
			next++
			p.Emissions++
			switch p.Emissions {
			case 1:
				p.firstArrival = c.Arrival
				p.firstSupply = float64(c.Frames) / rate
			case 2:
				p.Deficit = ptr(max(0, c.Arrival-p.firstArrival-p.firstSupply))
				p.SecondStall = ptr(0.)
				if p.firstRelease != nil {
					p.ConditionedDeficit = ptr(max(0, c.Arrival-*p.firstRelease-float64(p.releasedFrames)/rate))
				}
			}
			pcm := d.pcm[2*c.Offset : 2*(c.Offset+c.Frames)]
			for len(pcm) > 0 {
				n := min(len(pcm), transportBytes)
				ended = c.WireEnd && n == len(pcm)
				out := cond.Push(pcm[:n], ended)
				pcm = pcm[n:]
				if err := r.emit(req, "pcm", &id, c.Arrival, out); err != nil {
					return err
				}
			}
		}
		if !ended {
			if err := r.emit(req, "empty_eos", nil, req.Done, cond.Push(nil, true)); err != nil {
				return err
			}
		}
		leading = cond.Leading()
	}
	for i := 1; i < len(r.metrics.Phrases); i++ {
		prev, p := r.metrics.Phrases[i-1], &r.metrics.Phrases[i]
		if prev.Offset != nil && p.Onset != nil {
			p.Pause = ptr(*p.Onset - *prev.Offset)
			p.PauseError = ptr(*p.Pause - max(time.Duration(0), p.SourceStart-prev.SourceEnd).Seconds())
		}
	}
	totals := r.clock.Totals()
	r.metrics.Stalls = totals.Stalls
	r.metrics.Stall = totals.StallTime.Seconds()
	r.metrics.PausesAdded = totals.PausesAdded.Seconds()
	r.metrics.Drift = totals.Drift.Seconds()
	end := max(frame(r.clock.End()), r.wav.frames)
	r.metrics.End = float64(end) / rate
	return r.wav.finish(end)
}
