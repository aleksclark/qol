package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"time"
)

type request struct {
	Index   int     `json:"index"`
	Phrase  int     `json:"phrase"`
	Open    bool    `json:"open"`
	Started float64 `json:"started"`
	Done    float64 `json:"done"`
}
type slot struct {
	Start   time.Duration `json:"source_start_ns"`
	End     time.Duration `json:"source_end_ns"`
	Silence time.Duration `json:"silence_ns"`
}
type emission struct {
	Request int     `json:"request"`
	Arrival float64 `json:"arrival_s"`
	Offset  int     `json:"audio_offset_frames"`
	Frames  int     `json:"frames"`
	WireEnd bool    `json:"wire_end"`
}

func rows[T any](path string, required ...string) ([]T, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var rows []T
	s := bufio.NewScanner(f)
	s.Buffer(make([]byte, 4096), 16<<20)
	for s.Scan() {
		var fields map[string]json.RawMessage
		var row T
		if err := json.Unmarshal(s.Bytes(), &fields); err != nil {
			return nil, fmt.Errorf("%s:%d: %w", path, len(rows)+1, err)
		}
		for _, key := range required {
			if v := fields[key]; v == nil || string(v) == "null" {
				return nil, fmt.Errorf("%s:%d: missing %s", path, len(rows)+1, key)
			}
		}
		if err := json.Unmarshal(s.Bytes(), &row); err != nil {
			return nil, fmt.Errorf("%s:%d: %w", path, len(rows)+1, err)
		}
		rows = append(rows, row)
	}
	return rows, s.Err()
}

type armData struct {
	requests []request
	slots    []slot
	chunks   []emission
	pcm      []byte
}

func load(arm, plan string) (armData, error) {
	var d armData
	var err error
	d.requests, err = rows[request](filepath.Join(arm, "requests.jsonl"), "index", "phrase", "started", "done", "open")
	if err != nil {
		return d, err
	}
	d.slots, err = rows[slot](plan, "source_start_ns", "source_end_ns", "silence_ns")
	if err != nil {
		return d, err
	}
	d.chunks, err = rows[emission](filepath.Join(arm, "chunks.jsonl"), "request", "arrival_s", "audio_offset_frames", "frames", "wire_end")
	if err != nil {
		return d, err
	}
	d.pcm, err = readPCM(filepath.Join(arm, "audio.wav"))
	if err != nil {
		return d, err
	}
	return d, d.validate()
}
func (d armData) validate() error {
	if len(d.requests) == 0 || len(d.slots) < len(d.requests) {
		return fmt.Errorf("cannot match %d requests to %d plan rows", len(d.requests), len(d.slots))
	}
	var done float64
	phrase := 0
	for i, r := range d.requests {
		s := d.slots[i]
		if r.Index != i || r.Phrase != phrase || r.Started < done || r.Done < r.Started || r.Done > maxWAVSeconds {
			return fmt.Errorf("request %d: invalid index, phrase or times", i)
		}
		if s.Start < 0 || s.End < s.Start || s.Silence < 0 || s.Silence.Seconds() > maxWAVSeconds || i > 0 && d.requests[i-1].Open && s.Silence != 0 {
			return fmt.Errorf("plan row %d: invalid source span or slot silence", i+1)
		}
		if !r.Open {
			phrase++
		}
		done = r.Done
	}
	offset, prev := 0, -1
	var at float64
	ended := false
	for i, c := range d.chunks {
		if c.Request < 0 || c.Request >= len(d.requests) || c.Request < prev || c.Request == prev && ended {
			return fmt.Errorf("chunk %d: invalid request or PCM after EOS", i)
		}
		r := d.requests[c.Request]
		if c.Arrival < at || c.Arrival < r.Started || c.Arrival > r.Done || c.WireEnd && r.Open {
			return fmt.Errorf("chunk %d: invalid arrival or EOS on open request", i)
		}
		if c.Frames <= 0 || c.Offset != offset || c.Frames > len(d.pcm)/2-offset {
			return fmt.Errorf("chunk %d: invalid WAV range", i)
		}
		offset += c.Frames
		prev, ended, at = c.Request, c.WireEnd, c.Arrival
	}
	if offset == 0 || offset != len(d.pcm)/2 {
		return fmt.Errorf("chunks cover %d frames of %d", offset, len(d.pcm)/2)
	}
	return nil
}
