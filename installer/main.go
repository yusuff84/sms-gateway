// SMSGateway-Setup: zero-touch USB provisioning of Android phones for SMS Gateway.
//
// Download it from the admin panel (Подключение телефонов → USB-установщик): the server URL and an
// enrollment code are appended to the .exe, so the operator only plugs phones in with USB debugging on.
package main

import (
	"embed"
	"encoding/json"
	"flag"
	"fmt"
	"io/fs"
	"log"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

//go:embed ui/*
var uiFS embed.FS

var version = "1.2.0"

func main() {
	serverFlag := flag.String("server", "", "адрес сервера, например https://sms.example.com")
	codeFlag := flag.String("code", "", "код подключения из админки")
	noBrowser := flag.Bool("no-browser", false, "не открывать браузер")
	port := flag.Int("port", 0, "порт локального интерфейса (0 = случайный)")
	noScreen := flag.Bool("allow-screen-off", false, "не держать экран включённым на зарядке")
	keepLock := flag.Bool("keep-lock-screen", false, "не отключать экран блокировки")
	only := flag.String("serial", "", "работать только с телефоном с этим серийным номером (adb serial)")
	flag.Parse()

	log.SetFlags(log.Ltime)
	fmt.Println("==============================================")
	fmt.Println("  SMS Gateway — автонастройка телефонов (USB)")
	fmt.Println("  версия", version)
	fmt.Println("==============================================")

	holder := &configHolder{}
	switch {
	case *serverFlag != "" && *codeFlag != "":
		holder.Set(&Config{Server: normalizeServer(*serverFlag), Code: strings.ToUpper(*codeFlag), Source: "flags"})
	default:
		if c, err := readEmbeddedConfig(); err == nil {
			c.Server = normalizeServer(c.Server)
			holder.Set(c)
		} else if c := loadSavedConfig(); c != nil {
			holder.Set(c)
		}
	}
	if c := holder.Get(); c != nil {
		log.Printf("Сервер: %s   код: %s   (%s)", c.Server, c.Code, c.Source)
	} else {
		log.Printf("Сервер и код не заданы — укажите их в окне браузера")
	}

	adb, err := findADB()
	if err != nil {
		log.Printf("ОШИБКА: %v", err)
		waitExit()
		return
	}
	log.Printf("ADB: %s", adb.path)
	if err := adb.StartServer(); err != nil {
		log.Printf("adb start-server: %v", err)
	}

	mgr := NewManager(adb, holder)
	mgr.Only = *only
	mgr.KeepScreenOn = !*noScreen
	mgr.NoLockScreen = !*keepLock
	go mgr.Loop()

	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", *port))
	if err != nil {
		log.Printf("ОШИБКА: не удалось открыть локальный порт: %v", err)
		waitExit()
		return
	}
	uiURL := "http://" + ln.Addr().String() + "/"
	log.Printf("Окно управления: %s", uiURL)
	if !*noBrowser {
		go func() {
			time.Sleep(300 * time.Millisecond)
			_ = openBrowser(uiURL)
		}()
	}
	fmt.Println()
	fmt.Println("Подключайте телефоны по USB (с включённой отладкой по USB).")
	fmt.Println("Чтобы завершить работу — закройте это окно.")
	fmt.Println()

	log.Fatal(http.Serve(ln, newHandler(mgr, holder)))
}

func waitExit() {
	fmt.Println("\nНажмите Enter для выхода…")
	var b [1]byte
	_, _ = os.Stdin.Read(b[:])
}

func newHandler(mgr *Manager, holder *configHolder) http.Handler {
	mux := http.NewServeMux()
	sub, _ := fs.Sub(uiFS, "ui")
	mux.Handle("/", http.FileServer(http.FS(sub)))

	writeJSON := func(w http.ResponseWriter, v any) {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(v)
	}

	// Only same-origin POSTs from our own page (protects against other sites poking localhost)
	sameOrigin := func(r *http.Request) bool {
		o := r.Header.Get("Origin")
		return o == "" || o == "http://"+r.Host
	}

	mux.HandleFunc("/api/state", func(w http.ResponseWriter, r *http.Request) {
		phones, logs := mgr.Snapshot()
		writeJSON(w, map[string]any{
			"config":         holder.Get(),
			"phones":         phones,
			"logs":           logs,
			"auto":           mgr.Auto,
			"keep_screen_on": mgr.KeepScreenOn,
			"no_lock_screen": mgr.NoLockScreen,
			"version":        version,
		})
	})

	mux.HandleFunc("/api/check", func(w http.ResponseWriter, r *http.Request) {
		c := holder.Get()
		if c == nil {
			writeJSON(w, map[string]any{"ok": false, "reason": "Сервер не задан"})
			return
		}
		res, err := checkCode(c)
		if err != nil {
			writeJSON(w, map[string]any{"ok": false, "reason": "Нет связи с сервером: " + err.Error()})
			return
		}
		info, _ := fetchAppInfo(c)
		writeJSON(w, map[string]any{"ok": res.Valid, "reason": res.Reason, "code": res, "app": info})
	})

	mux.HandleFunc("/api/config", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || !sameOrigin(r) {
			http.Error(w, "forbidden", 403)
			return
		}
		var in struct{ Server, Code, Link string }
		_ = json.NewDecoder(r.Body).Decode(&in)
		var c *Config
		if in.Link != "" {
			c = parseLink(in.Link)
		}
		if c == nil {
			c = &Config{Server: normalizeServer(in.Server), Code: strings.ToUpper(strings.TrimSpace(in.Code))}
		}
		if c.Server == "" || c.Code == "" {
			writeJSON(w, map[string]any{"ok": false, "reason": "Укажите адрес сервера и код"})
			return
		}
		c.Source = "ui"
		holder.Set(c)
		saveConfig(c)
		writeJSON(w, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/auto", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || !sameOrigin(r) {
			http.Error(w, "forbidden", 403)
			return
		}
		mgr.Auto = r.URL.Query().Get("on") == "1"
		writeJSON(w, map[string]any{"ok": true, "auto": mgr.Auto})
	})

	mux.HandleFunc("/api/options", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || !sameOrigin(r) {
			http.Error(w, "forbidden", 403)
			return
		}
		q := r.URL.Query()
		mgr.mu.Lock()
		if v := q.Get("keep_screen_on"); v != "" {
			mgr.KeepScreenOn = v == "1"
		}
		if v := q.Get("no_lock_screen"); v != "" {
			mgr.NoLockScreen = v == "1"
		}
		mgr.mu.Unlock()
		writeJSON(w, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/provision", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || !sameOrigin(r) {
			http.Error(w, "forbidden", 403)
			return
		}
		serial := r.URL.Query().Get("serial")
		if serial == "" {
			phones, _ := mgr.Snapshot()
			for _, p := range phones {
				if p.AdbState == "device" && p.Phase != "working" {
					mgr.Provision(p.Serial)
				}
			}
		} else {
			mgr.Provision(serial)
		}
		writeJSON(w, map[string]any{"ok": true})
	})
	return mux
}
