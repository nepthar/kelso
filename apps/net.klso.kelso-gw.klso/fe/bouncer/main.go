package main

import (
	"context"
	"flag"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

func main() {
	cfg := relay.Config{TLSAddr: ":443", HTTPAddr: ":80", QUICAddr: ":" + tunnel.DefaultPort, Key: os.Getenv("BOUNCER_KEY")}
	flag.IntVar(&cfg.Slots, "slots", relay.DefaultSlots, "maximum visitors (32 to 1024)")
	flag.StringVar(&cfg.QUICAddr, "quic", cfg.QUICAddr, "UDP address the gateway dials")
	flag.BoolVar(&cfg.Verbose, "verbose", false, "log each visitor")
	flag.Parse()
	if flag.NArg() != 0 {
		log.Fatal("usage: bouncer [-slots N] [-quic ADDRESS] [-verbose]")
	}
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
