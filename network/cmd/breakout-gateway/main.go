package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"

	"breakoutdesk/network/internal/gateway"
)

func main() {
	if run() != nil {
		// Never include configuration, URLs, tokens or transport error strings.
		_, _ = fmt.Fprintln(os.Stderr, "Breakout network startup unavailable")
		os.Exit(1)
	}
}

func run() error {
	reader := bufio.NewReaderSize(os.Stdin, 65537)
	line, err := reader.ReadSlice('\n')
	if err != nil && err != io.EOF {
		return fmt.Errorf("configuration unavailable")
	}
	config, err := gateway.ParseConfig(line)
	if err != nil {
		return err
	}
	runtime, err := gateway.Start(config)
	if err != nil {
		return err
	}
	defer runtime.Close(context.Background())
	if err := json.NewEncoder(os.Stdout).Encode(runtime.Descriptor); err != nil {
		return fmt.Errorf("ready channel unavailable")
	}
	closed := make(chan struct{})
	go func() { _, _ = io.Copy(io.Discard, reader); close(closed) }()
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	select {
	case <-ctx.Done():
	case <-closed:
	case <-runtime.Done():
	}
	return nil
}
