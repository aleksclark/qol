package main

import (
	"bytes"
	"encoding/json"
	"io"
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func store(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}
func fixture(t *testing.T) (string, string) {
	t.Helper()
	arm := t.TempDir()
	plan := filepath.Join(arm, "plan.jsonl")
	store(t, plan, []byte(`{"source_start_ns":200000000,"source_end_ns":400000000,"silence_ns":500000000}
{"source_start_ns":400000000,"source_end_ns":600000000,"silence_ns":0}
{"source_start_ns":800000000,"source_end_ns":900000000,"silence_ns":200000000}
`))
	store(t, filepath.Join(arm, "requests.jsonl"), []byte(`{"index":0,"phrase":0,"open":true,"started":0.6,"done":3}
{"index":1,"phrase":0,"open":false,"started":3,"done":6}
{"index":2,"phrase":1,"open":false,"started":6,"done":7}
`))
	store(t, filepath.Join(arm, "chunks.jsonl"), []byte(`{"request":0,"frames":44100,"audio_offset_frames":0,"arrival_s":1,"wire_end":false}
{"request":1,"frames":4410,"audio_offset_frames":44100,"arrival_s":4,"wire_end":true}
{"request":2,"frames":4410,"audio_offset_frames":48510,"arrival_s":6,"wire_end":true}
`))
	pcm := make([]byte, 52920*2)
	for i := 0; i < len(pcm); i += 2 {
		le.PutUint16(pcm[i:], 16000)
	}
	store(t, filepath.Join(arm, "audio.wav"), append(header(52920), pcm...))
	return arm, plan
}
func near(t *testing.T, got, want float64) {
	t.Helper()
	if math.Abs(got-want) > 1e-8 {
		t.Fatalf("got %.10f want %.10f", got, want)
	}
}
func TestArm(t *testing.T) {
	arm, plan := fixture(t)
	if err := run(arm, plan); err != nil {
		t.Fatal(err)
	}
	es, err := rows[event](filepath.Join(arm, "go-events.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	if len(es) != 7 {
		t.Fatalf("unexpected events: %+v", es)
	}
	// One pre-wire model emission released as two wire blocks plus the hold at empty EOS.
	if es[1].Frames != 32768-2205 || es[2].Frames != 44100-32768 || *es[1].Emission != 0 || *es[2].Emission != 0 || es[3].Frames != 2205 || es[3].Arrival != 3*time.Second || es[3].Kind != "empty_eos" {
		t.Fatal(es)
	}
	if es[0].Frames != rate/2 || !es[0].Silent || es[4].Arrival != 4*time.Second || es[4].Frames != 4410 || es[4].Position != 2500*time.Millisecond-time.Nanosecond {
		t.Fatalf("slot or final tail mismatch: %+v", es)
	}
	pcm, err := readPCM(filepath.Join(arm, "go-playout.wav"))
	if err != nil {
		t.Fatal(err)
	}
	sample := func(i int) uint16 { return le.Uint16(pcm[2*i:]) }
	if len(pcm)/2 != rate*62/10 || sample(rate) != 0 || sample(rate+330) != 16000 || sample(rate*4) != 16000 || sample(rate*42/10-1) != 0 || sample(rate*5) != 0 {
		t.Fatal("wrong rendered duration, silence, or phrase edges")
	}
	var m metrics
	b, err := os.ReadFile(filepath.Join(arm, "go-metrics.json"))
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(b, &m); err != nil {
		t.Fatal(err)
	}
	if m.Stalls != 2 || len(m.Phrases) != 2 {
		t.Fatalf("metrics: %s", b)
	}
	near(t, m.Stall, 1)
	near(t, m.PausesAdded, 2.3)
	near(t, m.Drift, 6.2-3.1)
	p := m.Phrases[0]
	near(t, *p.Deficit, 1)
	near(t, *p.SecondStall, .9)
	near(t, *p.ConditionedDeficit, 1)
	near(t, *p.Lag, .8+3./rate)
	if m.Phrases[1].Deficit != nil || p.Pause != nil {
		t.Fatal("undefined observations should be null")
	}
	near(t, *m.Phrases[1].PauseError, 1.6+6./rate)
	if err := run(arm, plan); err == nil {
		t.Fatal("overwrote successful arm")
	}
}
func TestRejectBrokenJoin(t *testing.T) {
	for _, tt := range []struct{ file, old, new string }{{"chunks.jsonl", "\"wire_end\":true", "\"unknown\":true"}, {"chunks.jsonl", "\"wire_end\":false", "\"wire_end\":true"}, {"chunks.jsonl", "48510", "48509"}, {"requests.jsonl", "\"index\":1", "\"index\":0"}, {"plan.jsonl", "\"silence_ns\":0", "\"silence_ns\":1"}, {"audio.wav", "RIFF", "RIFX"}} {
		t.Run(tt.file+tt.old, func(t *testing.T) {
			arm, plan := fixture(t)
			path := filepath.Join(arm, tt.file)
			b, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			changed := bytes.Replace(b, []byte(tt.old), []byte(tt.new), 1)
			store(t, path, changed)
			if err := run(arm, plan); err == nil {
				t.Fatal("accepted corrupt arm")
			}
			matches, _ := filepath.Glob(filepath.Join(arm, "go-*"))
			if len(matches) > 0 {
				t.Fatal(matches)
			}
		})
	}
}
func TestQuietOpenThenClose(t *testing.T) {
	arm, plan := fixture(t)
	d, err := load(arm, plan)
	if err != nil {
		t.Fatal(err)
	}
	clear(d.pcm[:44100*2])
	clear(d.pcm[44100*2 : (44100+1000)*2])
	clear(d.pcm[(48510-1000)*2 : 48510*2])
	var log strings.Builder
	f, err := os.CreateTemp(t.TempDir(), "wav")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	r := renderer{events: json.NewEncoder(&log), wav: &wav{f: f}}
	if err := r.play(d); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(log.String(), `"frames":3292`) {
		t.Fatalf("quiet open must preserve leading trim; closed tail trims both margins: %s", log.String())
	}
	near(t, *r.metrics.Phrases[0].Onset, 4+441./rate)
}

func TestOpenCutoffUsesEmptyEOSNotClose(t *testing.T) {
	arm, plan := fixture(t)
	d, err := load(arm, plan)
	if err != nil {
		t.Fatal(err)
	}
	// A timed replay selected only the first request, but kept the full plan.
	d.requests, d.chunks, d.pcm = d.requests[:1], d.chunks[:1], d.pcm[:44100*2]
	if err := d.validate(); err != nil {
		t.Fatal(err)
	}
	f, err := os.CreateTemp(t.TempDir(), "open.wav")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	r := renderer{events: json.NewEncoder(io.Discard), wav: &wav{f: f}}
	if err := r.play(d); err != nil {
		t.Fatal(err)
	}
	pcm, err := readPCM(f.Name())
	if err != nil {
		t.Fatal(err)
	}
	if le.Uint16(pcm[len(pcm)-2:]) != 16000 || r.metrics.Phrases[0].Deficit != nil {
		t.Fatal("open cutoff faded the last sample or counted a fake emission")
	}
	d.slots = nil
	if err := d.validate(); err == nil {
		t.Fatal("accepted short plan")
	}
}
