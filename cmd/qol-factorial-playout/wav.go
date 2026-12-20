package main

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"math"
	"os"

	"github.com/aleksclark/qol/internal/worker"
)

const rate = worker.SynthesisSampleRate
const maxFrames = (math.MaxUint32 - 36) / 2
const maxWAVSeconds = float64(maxFrames) / rate

var le = binary.LittleEndian

// replay.py uses wave's canonical 44-byte mono PCM header.
func header(frames int64) []byte {
	h := make([]byte, 44)
	copy(h, "RIFF")
	le.PutUint32(h[4:], uint32(36+2*frames))
	copy(h[8:], "WAVEfmt ")
	le.PutUint32(h[16:], 16)
	le.PutUint16(h[20:], 1)
	le.PutUint16(h[22:], 1)
	le.PutUint32(h[24:], rate)
	le.PutUint32(h[28:], rate*2)
	le.PutUint16(h[32:], 2)
	le.PutUint16(h[34:], 16)
	copy(h[36:], "data")
	le.PutUint32(h[40:], uint32(2*frames))
	return h
}
func readPCM(path string) ([]byte, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	n := len(data) - 44
	if n < 0 || n%2 != 0 || int64(n)/2 > maxFrames || !bytes.Equal(data[:44], header(int64(n)/2)) {
		return nil, fmt.Errorf("%s: expected replay WAV (%d Hz mono PCM16 with canonical header)", path, rate)
	}
	return data[44:], nil
}

type wav struct {
	f      *os.File
	frames int64
}

func (w *wav) appendAt(start int64, data []byte) error {
	end := start + int64(len(data)/2)
	if start < w.frames || end > maxFrames {
		return fmt.Errorf("invalid rendered WAV range [%d,%d)", start, end)
	}
	// A sparse hole reads as digital silence without allocating a wall-clock-sized buffer.
	if _, err := w.f.WriteAt(data, 44+2*start); err != nil {
		return err
	}
	w.frames = end
	return nil
}
func (w *wav) finish(end int64) error {
	end = max(end, w.frames)
	if end > maxFrames {
		return fmt.Errorf("rendered WAV exceeds RIFF limit")
	}
	if err := w.f.Truncate(44 + 2*end); err != nil {
		return err
	}
	_, err := w.f.WriteAt(header(end), 0)
	return err
}
