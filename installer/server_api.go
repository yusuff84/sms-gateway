package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"time"
)

var httpClient = &http.Client{Timeout: 5 * time.Minute}

type AppInfo struct {
	Available   bool    `json:"available"`
	VersionCode *int    `json:"version_code"`
	VersionName *string `json:"version_name"`
	Size        *int64  `json:"size"`
	ApkPath     string  `json:"apk_path"`
}

type CodeCheck struct {
	Valid     bool    `json:"valid"`
	Reason    string  `json:"reason"`
	Label     string  `json:"label"`
	Uses      int     `json:"uses"`
	MaxUses   *int    `json:"max_uses"`
	ExpiresAt *string `json:"expires_at"`
}

func getJSON(u string, v any) error {
	resp, err := httpClient.Get(u)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("HTTP %d от %s", resp.StatusCode, u)
	}
	return json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(v)
}

func checkCode(c *Config) (*CodeCheck, error) {
	var r CodeCheck
	err := getJSON(c.Server+"/api/v1/provision/check-code?code="+url.QueryEscape(c.Code), &r)
	return &r, err
}

func fetchAppInfo(c *Config) (*AppInfo, error) {
	var r AppInfo
	err := getJSON(c.Server+"/api/v1/provision/app-info", &r)
	return &r, err
}

// apkCache downloads the APK once per (server, size, version) and reuses it for all phones.
type apkCache struct {
	mu      sync.Mutex
	key     string
	path    string
	info    *AppInfo
	fetched time.Time
}

func (a *apkCache) Get(c *Config) (string, *AppInfo, error) {
	a.mu.Lock()
	defer a.mu.Unlock()

	// A local sms-gateway.apk next to the installer wins (offline / custom builds)
	if exe, err := os.Executable(); err == nil {
		local := filepath.Join(filepath.Dir(exe), "sms-gateway.apk")
		if _, err := os.Stat(local); err == nil {
			return local, &AppInfo{Available: true}, nil
		}
	}

	if a.info != nil && time.Since(a.fetched) < 2*time.Minute && a.path != "" {
		return a.path, a.info, nil
	}
	info, err := fetchAppInfo(c)
	if err != nil {
		if a.path != "" {
			return a.path, a.info, nil
		}
		return "", nil, fmt.Errorf("не удалось получить информацию о приложении: %v", err)
	}
	if !info.Available {
		return "", info, nil
	}
	size := int64(0)
	if info.Size != nil {
		size = *info.Size
	}
	ver := 0
	if info.VersionCode != nil {
		ver = *info.VersionCode
	}
	key := fmt.Sprintf("%s|%d|%d", c.Server, size, ver)
	h := sha256.Sum256([]byte(key))
	path := filepath.Join(appDataDir(), "apk-"+hex.EncodeToString(h[:6])+".apk")

	if st, err := os.Stat(path); err != nil || (size > 0 && st.Size() != size) {
		resp, err := httpClient.Get(c.Server + "/download/sms-gateway.apk")
		if err != nil {
			return "", info, fmt.Errorf("скачивание APK: %v", err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return "", info, fmt.Errorf("скачивание APK: HTTP %d", resp.StatusCode)
		}
		tmp := path + ".part"
		f, err := os.Create(tmp)
		if err != nil {
			return "", info, err
		}
		if _, err := io.Copy(f, resp.Body); err != nil {
			f.Close()
			return "", info, fmt.Errorf("скачивание APK: %v", err)
		}
		f.Close()
		if err := os.Rename(tmp, path); err != nil {
			return "", info, err
		}
	}
	a.key, a.path, a.info, a.fetched = key, path, info, time.Now()
	return path, info, nil
}
