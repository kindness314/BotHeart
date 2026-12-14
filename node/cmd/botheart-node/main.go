package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/kindness314/BotHeart/node/internal/config"
	"github.com/kindness314/BotHeart/node/internal/executor"
	"github.com/kindness314/BotHeart/node/internal/tunnel"
)

func main() {
	cfgPath := flag.String("config", "node.json", "path to node JSON configuration")
	validateOnly := flag.Bool("validate", false, "validate config and exit")
	flag.Parse()

	cfg, err := config.Load(*cfgPath)
	if err != nil {
		log.Fatalf("[botheart-node] config error: %v", err)
	}
	if *validateOnly {
		fmt.Printf("OK: node_id=%s services=%d hub=%s\n", cfg.NodeID, len(cfg.Services), cfg.HubWSURL)
		return
	}
	if _, err := cfg.ResolveNodeToken(); err != nil {
		log.Fatalf("[botheart-node] auth error: %v", err)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	exec := executor.New(cfg)
	client := tunnel.New(cfg, exec)
	log.Printf("[node:%s] state=Starting version=%s services=%d", cfg.NodeID, tunnel.AgentVersion, len(cfg.Services))
	if err := client.Run(ctx); err != nil {
		log.Fatalf("[botheart-node] fatal: %v", err)
	}
}
