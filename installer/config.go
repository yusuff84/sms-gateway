package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// Config is baked into the .exe by the admin panel (appended trailer) or entered in the UI.
type Config struct {
	Server string `json:"server"`
	Code   string `json:"code"`
	Label  string `json:"label,omitempty"`
	Source string `json:"-"` // embedded | file | flags | ui
}

var trailerMagic = []byte("SMSGWCFG")

// readEmbeddedConfig reads <json><uint32 LE len><magic> from the end of our own executable.
func readEmbeddedConfig() (*Config, error) {
	exe, err := os.Executable()
	if err != nil {
		return nil, err
	}
	f, err := os.Open(exe)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return nil, err
	}
	size := st.Size()
	if size < 12 {
		return nil, errors.New("no trailer")
	}
	tail := make([]byte, 12)
	if _, err := f.ReadAt(tail, size-12); err != nil {
		return nil, err
	}
	if !bytes.Equal(tail[4:], trailerMagic) {
		return nil, errors.New("no trailer")
	}
	n := int64(binary.LittleEndian.Uint32(tail[:4]))
	if n <= 0 || n > 64*1024 || n > size-12 {
		return nil, errors.New("bad trailer")
	}
	buf := make([]byte, n)
	if _, err := f.ReadAt(buf, size-12-n); err != nil {
		return nil, err
	}
	var c Config
	if err := json.Unmarshal(buf, &c); err != nil {
		return nil, err
	}
	c.Source = "embedded"
	return &c, nil
}

func appDataDir() string {
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		if h, err := os.UserCacheDir(); err == nil {
			base = h
		} else {
			base = os.TempDir()
		}
	}
	d := filepath.Join(base, "SMSGatewaySetup")
	_ = os.MkdirAll(d, 0o755)
	return d
}

func configFilePath() string { return filepath.Join(appDataDir(), "config.json") }

func loadSavedConfig() *Config {
	data, err := os.ReadFile(configFilePath())
	if err != nil {
		return nil
	}
	var c Config
	if json.Unmarshal(data, &c) != nil || c.Server == "" || c.Code == "" {
		return nil
	}
	c.Source = "file"
	return &c
}

func saveConfig(c *Config) {
	data, _ := json.MarshalIndent(c, "", "  ")
	_ = os.WriteFile(configFilePath(), data, 0o644)
}

// normalizeServer: "sms.example.com/" → "https://sms.example.com"
func normalizeServer(s string) string {
	s = strings.TrimSpace(s)
	if s == "" {
		return s
	}
	switch {
	case strings.HasPrefix(s, "wss://"):
		s = "https://" + s[6:]
	case strings.HasPrefix(s, "ws://"):
		s = "http://" + s[5:]
	case strings.HasPrefix(s, "http://"), strings.HasPrefix(s, "https://"):
	default:
		s = "https://" + s
	}
	return strings.TrimRight(s, "/")
}

// parseLink accepts smsgw://enroll?s=..&c=.. (copied from the admin panel)
func parseLink(raw string) *Config {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.Scheme != "smsgw" {
		return nil
	}
	q := u.Query()
	if q.Get("s") == "" || q.Get("c") == "" {
		return nil
	}
	return &Config{Server: normalizeServer(q.Get("s")), Code: strings.ToUpper(strings.TrimSpace(q.Get("c")))}
}

type configHolder struct {
	mu  sync.RWMutex
	cfg *Config
}

func (h *configHolder) Get() *Config {
	h.mu.RLock()
	defer h.mu.RUnlock()
	if h.cfg == nil {
		return nil
	}
	c := *h.cfg
	return &c
}

func (h *configHolder) Set(c *Config) {
	h.mu.Lock()
	h.cfg = c
	h.mu.Unlock()
}
