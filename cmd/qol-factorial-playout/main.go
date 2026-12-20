// Command qol-factorial-playout reconstructs the Go listener for one replay arm.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
)

func main() {
	arm := flag.String("arm", "", "replay output directory")
	plan := flag.String("plan", "", "ordered captured request plan (JSONL)")
	flag.Parse()
	if *arm == "" || *plan == "" || flag.NArg() != 0 {
		flag.Usage()
		os.Exit(2)
	}
	if err := run(*arm, *plan); err != nil {
		fmt.Fprintln(os.Stderr, "qol-factorial-playout:", err)
		os.Exit(1)
	}
}
func run(arm, plan string) error {
	d, err := load(arm, plan)
	if err != nil {
		return err
	}
	// Stage artifacts together. Link rather than truncate even if a destination
	// already exists (including symlinks to an input); publish metrics last.
	tmp, err := os.MkdirTemp(arm, ".go-playout-*")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	const events = "go-events.jsonl"
	const audio = "go-playout.wav"
	const stats = "go-metrics.json"
	log, err := os.Create(filepath.Join(tmp, events))
	if err != nil {
		return err
	}
	f, err := os.Create(filepath.Join(tmp, audio))
	if err != nil {
		log.Close()
		return err
	}
	r := renderer{events: json.NewEncoder(log), wav: &wav{f: f}}
	playErr := r.play(d)
	logErr := log.Close()
	wavErr := f.Close()
	if playErr != nil {
		return playErr
	}
	if logErr != nil {
		return logErr
	}
	if wavErr != nil {
		return wavErr
	}
	data, err := json.Marshal(r.metrics)
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(tmp, stats), append(data, '\n'), 0644); err != nil {
		return err
	}
	var created []string
	for _, name := range []string{events, audio, stats} {
		dst := filepath.Join(arm, name)
		if err := os.Link(filepath.Join(tmp, name), dst); err != nil {
			for _, p := range created {
				os.Remove(p)
			}
			return err
		}
		created = append(created, dst)
	}
	return nil
}
