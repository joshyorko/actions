package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRejectStaleReleaseExtraction(t *testing.T) {
	previous := ASSETS_VERSION
	ASSETS_VERSION = []byte("1.3.0")
	t.Cleanup(func() { ASSETS_VERSION = previous })
	dir := t.TempDir()
	path := filepath.Join(dir, "app_hash")
	oldHash := strings.Repeat("a", 64)
	newHash := strings.Repeat("b", 64)
	if err := os.WriteFile(path, []byte(oldHash), 0600); err != nil {
		t.Fatal(err)
	}
	if err := makeAssetExpansion(dir, newHash); err == nil {
		t.Fatal("mismatched extraction reported ready to execute")
	}
	if zipHashMatches(oldHash, dir) != HashMatches {
		t.Fatal("earlier release extraction changed")
	}
	if err := makeAssetExpansion(dir, oldHash); err != nil {
		t.Fatal(err)
	}
}
