package main

import (
	"context"
	"flag"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

func relayKey() (string, error) {
	if dir := os.Getenv("CREDENTIALS_DIRECTORY"); dir != "" {
		b, err := os.ReadFile(filepath.Join(dir, "bouncer-key"))
		return string(b), err
	}
	return os.Getenv("BOUNCER_KEY"), nil
}

func main() {
	cfg := relay.Config{TLSAddr: ":443", HTTPAddr: ":80", QUICAddr: ":" + tunnel.DefaultPort}
	flag.IntVar(&cfg.Slots, "slots", relay.DefaultSlots, "maximum visitors (32 to 1024)")
	flag.IntVar(&cfg.Refusals, "refusals", 64, "maximum admission refusals per report (0 to 1024)")
	flag.StringVar(&cfg.QUICAddr, "quic", cfg.QUICAddr, "UDP address the gateway dials")
	flag.BoolVar(&cfg.Verbose, "verbose", false, "log each visitor")
	flag.Parse()
	if flag.NArg() != 0 {
		log.Fatal("usage: bouncer [-slots N] [-refusals N] [-quic ADDRESS] [-verbose]")
	}
	key, err := relayKey()
	if err != nil {
		log.Fatal(err)
	}
	cfg.Key = key
	r, err := relay.New(cfg)
	if err != nil {
		log.Fatal(err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := r.Run(ctx); err != nil {
		log.Fatal(err)
	}
}
