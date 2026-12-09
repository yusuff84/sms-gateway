//go:build !windows

package main

import "errors"

// On macOS/Linux (development) the system adb is used.
func extractBundledADB() (string, error) { return "", errors.New("no bundled adb") }
