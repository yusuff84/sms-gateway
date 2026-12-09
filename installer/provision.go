package main

import (
	"encoding/json"
	"fmt"
	"log"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const pkg = "com.smsgateway.app"

// Phone status shown in the UI
type Phone struct {
	Serial    string   `json:"serial"`
	Model     string   `json:"model"`
	Android   string   `json:"android"`
	AdbState  string   `json:"adb_state"`
	Phase     string   `json:"phase"` // waiting | auth | working | done | error | disconnected
	Step      string   `json:"step"`
	Message   string   `json:"message"`
	Name      string   `json:"name"`
	Steps     []string `json:"steps"`
	UpdatedAt int64    `json:"updated_at"`
	Connected bool     `json:"connected"`
	Hint      string   `json:"hint,omitempty"` // manual step that cannot be automated on this brand
}

// oemHint: brand-specific battery killers that adb cannot switch off.
func oemHint(manufacturer string) string {
	switch {
	case strings.Contains(manufacturer, "samsung"):
		return "Samsung: Настройки → Батарея → Ограничения фоновой работы → «Приложения, которые никогда не спят» → добавьте SMS Gateway Pro."
	case strings.Contains(manufacturer, "xiaomi"), strings.Contains(manufacturer, "redmi"), strings.Contains(manufacturer, "poco"):
		return "Xiaomi: О приложении SMS Gateway Pro → Контроль активности → «Нет ограничений»; в списке недавних приложений закрепите его замком."
	case strings.Contains(manufacturer, "huawei"), strings.Contains(manufacturer, "honor"):
		return "Huawei/Honor: Настройки → Батарея → Запуск приложений → SMS Gateway Pro → управлять вручную, включите все три переключателя."
	case strings.Contains(manufacturer, "oppo"), strings.Contains(manufacturer, "realme"), strings.Contains(manufacturer, "oneplus"), strings.Contains(manufacturer, "vivo"):
		return "Откройте сведения о приложении SMS Gateway Pro → Батарея → разрешите фоновую активность / автозапуск."
	}
	return ""
}

type Manager struct {
	adb  *ADB
	cfg  *configHolder
	apk  *apkCache
	mu   sync.Mutex
	pp   map[string]*Phone
	busy map[string]bool
	Auto bool
	// Options for dedicated gateway phones (toggles in the UI)
	KeepScreenOn bool   // screen never turns off while charging
	NoLockScreen bool   // remove the lock screen (only possible when no PIN/password is set)
	Only         string // optional serial filter
	logs         []string
}

func NewManager(adb *ADB, cfg *configHolder) *Manager {
	return &Manager{adb: adb, cfg: cfg, apk: &apkCache{}, pp: map[string]*Phone{}, busy: map[string]bool{}, Auto: true,
		KeepScreenOn: true, NoLockScreen: true}
}

func (m *Manager) logf(format string, a ...any) {
	line := time.Now().Format("15:04:05") + "  " + fmt.Sprintf(format, a...)
	log.Println(fmt.Sprintf(format, a...))
	m.mu.Lock()
	m.logs = append(m.logs, line)
	if len(m.logs) > 300 {
		m.logs = m.logs[len(m.logs)-300:]
	}
	m.mu.Unlock()
}

func (m *Manager) Snapshot() ([]Phone, []string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]Phone, 0, len(m.pp))
	for _, p := range m.pp {
		c := *p
		c.Steps = append([]string(nil), p.Steps...)
		out = append(out, c)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Serial < out[j].Serial })
	logs := append([]string(nil), m.logs...)
	return out, logs
}

func (m *Manager) update(serial string, fn func(p *Phone)) {
	m.mu.Lock()
	defer m.mu.Unlock()
	p := m.pp[serial]
	if p == nil {
		p = &Phone{Serial: serial}
		m.pp[serial] = p
	}
	fn(p)
	p.UpdatedAt = time.Now().UnixMilli()
}

func (m *Manager) step(serial, text string) {
	m.update(serial, func(p *Phone) {
		p.Step = text
		p.Steps = append(p.Steps, text)
	})
	m.logf("[%s] %s", serial, text)
}

// Loop polls `adb devices` and provisions newly connected authorized phones.
func (m *Manager) Loop() {
	for {
		m.scan()
		time.Sleep(2 * time.Second)
	}
}

func (m *Manager) scan() {
	devs, err := m.adb.Devices()
	if err != nil {
		m.logf("adb devices: %v", err)
		_ = m.adb.StartServer()
		return
	}
	seen := map[string]bool{}
	for _, d := range devs {
		if m.Only != "" && d.Serial != m.Only {
			continue
		}
		seen[d.Serial] = true
		d := d
		var start bool
		m.update(d.Serial, func(p *Phone) {
			wasGone := p.AdbState == "" || p.Phase == "disconnected"
			p.AdbState = d.State
			if d.Model != "" {
				p.Model = d.Model
			}
			switch d.State {
			case "device":
				if wasGone || p.Phase == "auth" || p.Phase == "" {
					p.Phase = "waiting"
					p.Message = ""
					p.Steps = nil
				}
				if p.Phase == "waiting" && m.Auto && !m.busy[d.Serial] && m.cfg.Get() != nil {
					start = true
				}
			case "unauthorized":
				p.Phase = "auth"
				p.Message = "Подтвердите «Разрешить отладку по USB» на экране телефона"
			case "no permissions":
				p.Phase = "error"
				p.Message = "Нет доступа к USB-устройству (драйвер / права)"
			default:
				p.Phase = "auth"
				p.Message = "Состояние: " + d.State + " — переподключите кабель"
			}
		})
		if start {
			m.Provision(d.Serial)
		}
	}
	m.mu.Lock()
	for s, p := range m.pp {
		if !seen[s] && p.Phase != "disconnected" {
			if p.Phase == "done" {
				p.Message = "Готово · отключён от USB"
			}
			p.Phase = "disconnected"
			p.AdbState = ""
		}
	}
	m.mu.Unlock()
}

// Provision runs the full setup on one phone in the background.
func (m *Manager) Provision(serial string) {
	m.mu.Lock()
	if m.busy[serial] {
		m.mu.Unlock()
		return
	}
	m.busy[serial] = true
	m.mu.Unlock()

	m.update(serial, func(p *Phone) { p.Phase = "working"; p.Message = ""; p.Steps = nil; p.Connected = false })
	go func() {
		defer func() {
			m.mu.Lock()
			delete(m.busy, serial)
			m.mu.Unlock()
		}()
		if err := m.provision(serial); err != nil {
			m.update(serial, func(p *Phone) { p.Phase = "error"; p.Message = err.Error() })
			m.logf("[%s] ОШИБКА: %v", serial, err)
		}
	}()
}

var reVersionCode = regexp.MustCompile(`versionCode=(\d+)`)

func (m *Manager) provision(serial string) error {
	cfg := m.cfg.Get()
	if cfg == nil {
		return fmt.Errorf("не задан сервер и код подключения")
	}
	a := m.adb
	sh := func(cmd string) (string, error) { return a.Shell(serial, 60*time.Second, cmd) }

	// 1. Device info
	m.step(serial, "Чтение информации о телефоне")
	props, _ := sh("getprop ro.product.manufacturer; getprop ro.product.model; getprop ro.build.version.release; getprop ro.build.version.sdk")
	lines := strings.Split(props, "\n")
	get := func(i int) string {
		if i < len(lines) {
			return strings.TrimSpace(lines[i])
		}
		return ""
	}
	sdk, _ := strconv.Atoi(get(3))
	m.update(serial, func(p *Phone) {
		model := strings.TrimSpace(get(0) + " " + get(1))
		if model != "" {
			p.Model = model
		}
		p.Android = get(2)
	})
	if sdk > 0 && sdk < 26 {
		return fmt.Errorf("нужен Android 8.0 или новее (на телефоне Android %s)", get(2))
	}

	// 2. Install / update the app
	installedCode := -1
	if out, err := sh("dumpsys package " + pkg + " | grep versionCode= | head -n 1"); err == nil {
		if mm := reVersionCode.FindStringSubmatch(out); mm != nil {
			installedCode, _ = strconv.Atoi(mm[1])
		}
	}
	apkPath, info, apkErr := m.apk.Get(cfg)
	needInstall := installedCode < 0
	if info != nil && info.VersionCode != nil && installedCode >= 0 && *info.VersionCode > installedCode {
		needInstall = true
	}
	if needInstall {
		if apkPath == "" {
			if apkErr != nil {
				return apkErr
			}
			return fmt.Errorf("APK приложения не загружен на сервер (Админка → Подключение телефонов → Файлы)")
		}
		if installedCode < 0 {
			m.step(serial, "Установка приложения")
		} else {
			m.step(serial, fmt.Sprintf("Обновление приложения (v%d → новая)", installedCode))
		}
		out, err := a.Install(serial, apkPath)
		if err != nil || !strings.Contains(out, "Success") {
			if strings.Contains(out, "INSTALL_FAILED_UPDATE_INCOMPATIBLE") || strings.Contains(out, "signatures do not match") ||
				strings.Contains(out, "INSTALL_FAILED_VERSION_DOWNGRADE") {
				m.step(serial, "Подпись/версия не совпадает — переустановка")
				_, _ = a.Uninstall(serial, pkg)
				out, err = a.Install(serial, apkPath)
			}
			if err != nil || !strings.Contains(out, "Success") {
				hint := ""
				if strings.Contains(out, "INSTALL_FAILED_USER_RESTRICTED") {
					hint = " — на Xiaomi включите «Установка через USB» в настройках разработчика"
				}
				return fmt.Errorf("установка не удалась: %s%s", lastLine(out), hint)
			}
		}
	} else {
		m.step(serial, fmt.Sprintf("Приложение уже установлено (версия %d)", installedCode))
	}

	// 3. Permissions
	m.step(serial, "Выдача разрешений (SMS, телефон, уведомления)")
	perms := []string{"android.permission.SEND_SMS", "android.permission.READ_PHONE_STATE"}
	if sdk >= 33 {
		perms = append(perms, "android.permission.POST_NOTIFICATIONS")
	}
	var permErrs []string
	for _, pr := range perms {
		if out, err := sh("pm grant " + pkg + " " + pr); err != nil || strings.Contains(out, "Exception") {
			permErrs = append(permErrs, pr[strings.LastIndex(pr, ".")+1:])
		}
	}
	if len(permErrs) > 0 {
		m.step(serial, "Не удалось выдать: "+strings.Join(permErrs, ", ")+" (приложение спросит само)")
	}

	// 4. Battery / background restrictions
	m.step(serial, "Отключение оптимизации батареи и фоновых ограничений")
	_, _ = sh("dumpsys deviceidle whitelist +" + pkg)
	_, _ = sh("cmd appops set " + pkg + " RUN_IN_BACKGROUND allow")
	_, _ = sh("cmd appops set " + pkg + " RUN_ANY_IN_BACKGROUND allow")
	if sdk >= 28 {
		_, _ = sh("am set-standby-bucket " + pkg + " active")
	}
	_, _ = sh("am set-inactive " + pkg + " false")
	_, _ = sh("cmd appops set " + pkg + " AUTO_REVOKE_PERMISSIONS_IF_UNUSED ignore")
	_, _ = sh("cmd appops set " + pkg + " SYSTEM_EXEMPT_FROM_HIBERNATION allow")
	// Phone-wide: this is a dedicated gateway phone, nothing should put apps or Wi-Fi to sleep
	for _, c := range []string{
		"settings put global adaptive_battery_management_enabled 0",
		"settings put global app_standby_enabled 0",
		"settings put global low_power 0",
		"settings put global wifi_sleep_policy 2",
		"settings put global mobile_data_always_on 1",
		"cmd power set-mode 0",
	} {
		_, _ = sh(c)
	}
	manufacturer := strings.ToLower(get(0))
	if strings.Contains(manufacturer, "xiaomi") || strings.Contains(manufacturer, "redmi") || strings.Contains(manufacturer, "poco") {
		// MIUI/HyperOS private app-ops: 10008 = autostart, 10021 = start in background
		_, _ = sh("cmd appops set " + pkg + " 10008 allow")
		_, _ = sh("cmd appops set " + pkg + " 10021 allow")
	}

	// 4b. Screen & lock screen
	m.mu.Lock()
	keepOn, noLock := m.KeepScreenOn, m.NoLockScreen
	m.mu.Unlock()
	if keepOn {
		m.step(serial, "Экран не гаснет, пока телефон на зарядке")
		_, _ = sh("settings put global stay_on_while_plugged_in 7")
		_, _ = sh("settings put system screen_off_timeout 1800000")
	}
	if noLock {
		out, _ := sh("locksettings set-disabled true")
		if strings.Contains(strings.ToLower(out), "error") || strings.Contains(strings.ToLower(out), "exception") ||
			strings.Contains(strings.ToLower(out), "credential") {
			m.step(serial, "Экран блокировки не снят: на телефоне стоит PIN/пароль — уберите его вручную, если нужно")
		} else {
			m.step(serial, "Экран блокировки отключён")
		}
	}
	if hint := oemHint(manufacturer); hint != "" {
		m.update(serial, func(p *Phone) { p.Hint = hint })
	}

	// 5. Hand over server + code to the app
	m.step(serial, "Передача настроек подключения")
	bc := fmt.Sprintf("am broadcast -a %s.PROVISION -n %s/.receiver.ProvisionReceiver -f 0x20 --es server %s --es code %s",
		pkg, pkg, shellQuote(cfg.Server), shellQuote(cfg.Code))
	out, err := sh(bc)
	st, perr := parseBroadcast(out)
	if err != nil || perr != nil {
		return fmt.Errorf("приложение не приняло настройки: %s", lastLine(out))
	}
	if st.State == "error" {
		return fmt.Errorf("%s", st.Message)
	}

	// 6. Launch the app (it registers on the server and starts the gateway)
	m.step(serial, "Запуск приложения и регистрация на сервере")
	_, _ = sh("input keyevent KEYCODE_WAKEUP")
	if out, err := sh("am start -n " + pkg + "/.SetupActivity"); err != nil || strings.Contains(out, "Error") {
		return fmt.Errorf("не удалось запустить приложение: %s", lastLine(out))
	}

	// 7. Wait for the result
	started := time.Now()
	deadline := started.Add(90 * time.Second)
	lastLaunch := started
	okSince := time.Time{}
	lastMsg := ""
	for time.Now().Before(deadline) {
		time.Sleep(1500 * time.Millisecond)
		out, err := sh(fmt.Sprintf("am broadcast -a %s.STATUS -n %s/.receiver.ProvisionReceiver -f 0x20", pkg, pkg))
		if err != nil {
			continue
		}
		st, err := parseBroadcast(out)
		if err != nil {
			continue
		}
		if st.Message != "" && st.Message != lastMsg && st.State != "ok" {
			lastMsg = st.Message
			m.update(serial, func(p *Phone) { p.Message = st.Message })
		}
		switch st.State {
		case "error":
			return fmt.Errorf("%s", st.Message)
		case "ok":
			if okSince.IsZero() {
				okSince = time.Now()
				m.step(serial, "Зарегистрирован как «"+st.DeviceName+"»")
				m.update(serial, func(p *Phone) { p.Name = st.DeviceName })
			}
			if st.Connection == "CONNECTED" {
				m.step(serial, "Шлюз подключён к серверу")
				m.update(serial, func(p *Phone) {
					p.Phase = "done"
					p.Connected = true
					p.Message = "Готово — можно отключать кабель"
				})
				return nil
			}
			if time.Since(okSince) > 40*time.Second {
				m.update(serial, func(p *Phone) {
					p.Phase = "done"
					p.Message = "Настроен, но пока нет связи с сервером — проверьте интернет на телефоне"
				})
				return nil
			}
		case "pending":
			if time.Since(started) > 15*time.Second && time.Since(lastLaunch) > 10*time.Second {
				lastLaunch = time.Now()
				m.update(serial, func(p *Phone) {
					p.Message = "Разблокируйте экран телефона — приложение ждёт запуска"
				})
				_, _ = sh("input keyevent KEYCODE_WAKEUP")
				_, _ = sh("am start -n " + pkg + "/.SetupActivity")
			}
		}
	}
	return fmt.Errorf("телефон не ответил за 90 секунд — разблокируйте экран и нажмите «Повторить»")
}

type phoneStatus struct {
	State      string `json:"state"`
	Message    string `json:"message"`
	DeviceName string `json:"device_name"`
	Connection string `json:"connection"`
	Configured bool   `json:"configured"`
}

var reBroadcastData = regexp.MustCompile(`(?s)result=(-?\d+), data="(.*)"`)

func parseBroadcast(out string) (*phoneStatus, error) {
	mm := reBroadcastData.FindStringSubmatch(out)
	if mm == nil || mm[1] != "1" {
		return nil, fmt.Errorf("нет ответа от приложения")
	}
	var st phoneStatus
	if err := json.Unmarshal([]byte(mm[2]), &st); err != nil {
		return nil, err
	}
	return &st, nil
}

func lastLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.LastIndex(s, "\n"); i >= 0 {
		s = s[i+1:]
	}
	if len(s) > 300 {
		s = s[:300]
	}
	return s
}
