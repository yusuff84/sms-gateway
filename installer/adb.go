package main

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

type ADB struct {
	path string
}

// findADB: bundled copy (extracted from the .exe) → adb.exe next to the installer → PATH → Android SDK.
func findADB() (*ADB, error) {
	if p, err := extractBundledADB(); err == nil && p != "" {
		return &ADB{path: p}, nil
	}
	name := "adb"
	if runtime.GOOS == "windows" {
		name = "adb.exe"
	}
	if exe, err := os.Executable(); err == nil {
		for _, cand := range []string{
			filepath.Join(filepath.Dir(exe), name),
			filepath.Join(filepath.Dir(exe), "platform-tools", name),
		} {
			if st, err := os.Stat(cand); err == nil && !st.IsDir() {
				return &ADB{path: cand}, nil
			}
		}
	}
	if p, err := exec.LookPath(name); err == nil {
		return &ADB{path: p}, nil
	}
	for _, env := range []string{"ANDROID_HOME", "ANDROID_SDK_ROOT"} {
		if d := os.Getenv(env); d != "" {
			cand := filepath.Join(d, "platform-tools", name)
			if _, err := os.Stat(cand); err == nil {
				return &ADB{path: cand}, nil
			}
		}
	}
	if h, err := os.UserHomeDir(); err == nil {
		for _, cand := range []string{
			filepath.Join(h, "AppData", "Local", "Android", "Sdk", "platform-tools", name),
			filepath.Join(h, "Library", "Android", "sdk", "platform-tools", name),
		} {
			if _, err := os.Stat(cand); err == nil {
				return &ADB{path: cand}, nil
			}
		}
	}
	return nil, fmt.Errorf("adb не найден")
}

func (a *ADB) run(timeout time.Duration, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, a.path, args...)
	hideWindow(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	s := strings.TrimSpace(strings.ReplaceAll(out.String(), "\r\n", "\n"))
	if ctx.Err() == context.DeadlineExceeded {
		return s, fmt.Errorf("таймаут: adb %s", strings.Join(args, " "))
	}
	if err != nil {
		if s == "" {
			s = err.Error()
		}
		return s, fmt.Errorf("%s", s)
	}
	return s, nil
}

func (a *ADB) StartServer() error {
	_, err := a.run(30*time.Second, "start-server")
	return err
}

type AdbDevice struct {
	Serial string
	State  string // device | unauthorized | offline | no permissions ...
	Model  string
}

var reDevKV = regexp.MustCompile(`(\w+):(\S+)`)

func (a *ADB) Devices() ([]AdbDevice, error) {
	out, err := a.run(15*time.Second, "devices", "-l")
	if err != nil {
		return nil, err
	}
	var list []AdbDevice
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "List of devices") || strings.HasPrefix(line, "*") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		d := AdbDevice{Serial: fields[0], State: fields[1]}
		if fields[1] == "no" && len(fields) > 2 { // "no permissions"
			d.State = "no permissions"
		}
		for _, m := range reDevKV.FindAllStringSubmatch(line, -1) {
			if m[1] == "model" {
				d.Model = strings.ReplaceAll(m[2], "_", " ")
			}
		}
		list = append(list, d)
	}
	return list, nil
}

func (a *ADB) Shell(serial string, timeout time.Duration, command string) (string, error) {
	return a.run(timeout, "-s", serial, "shell", command)
}

func (a *ADB) Install(serial, apk string) (string, error) {
	return a.run(4*time.Minute, "-s", serial, "install", "-r", "-g", apk)
}

func (a *ADB) Uninstall(serial, pkg string) (string, error) {
	return a.run(60*time.Second, "-s", serial, "uninstall", pkg)
}

// shellQuote quotes a value for the device's /system/bin/sh
func shellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}
