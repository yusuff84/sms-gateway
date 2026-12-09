//go:build windows

package main

import (
	"bytes"
	"embed"
	"os"
	"path/filepath"
)

// platform-tools for Windows (adb.exe, AdbWinApi.dll, AdbWinUsbApi.dll) are embedded by build.sh
//
//go:embed adb/*
var adbFS embed.FS

func extractBundledADB() (string, error) {
	dir := filepath.Join(appDataDir(), "platform-tools")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", err
	}
	entries, err := adbFS.ReadDir("adb")
	if err != nil {
		return "", err
	}
	for _, e := range entries {
		data, err := adbFS.ReadFile("adb/" + e.Name())
		if err != nil {
			return "", err
		}
		target := filepath.Join(dir, e.Name())
		if old, err := os.ReadFile(target); err == nil && bytes.Equal(old, data) {
			continue
		}
		// adb.exe may be running from a previous session: write fails → keep the existing copy
		if err := os.WriteFile(target, data, 0o755); err != nil {
			if _, statErr := os.Stat(target); statErr != nil {
				return "", err
			}
		}
	}
	p := filepath.Join(dir, "adb.exe")
	if _, err := os.Stat(p); err != nil {
		return "", err
	}
	return p, nil
}
