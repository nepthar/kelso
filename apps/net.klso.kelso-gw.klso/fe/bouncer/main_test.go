package main

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestRelayKey(t *testing.T) {
	t.Setenv("BOUNCER_KEY", "from environment")
	t.Setenv("CREDENTIALS_DIRECTORY", "")
	if key, err := relayKey(); err != nil || key != "from environment" {
		t.Fatal("expected the standalone key")
	}

	dir := t.TempDir()
	t.Setenv("CREDENTIALS_DIRECTORY", dir)
	if _, err := relayKey(); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("missing systemd credential should fail without falling back")
	}
	if err := os.WriteFile(filepath.Join(dir, "bouncer-key"), []byte("from systemd"), 0600); err != nil {
		t.Fatal(err)
	}
	if key, err := relayKey(); err != nil || key != "from systemd" {
		t.Fatal("expected the systemd credential")
	}
}
