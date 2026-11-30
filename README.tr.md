<div align="center">

# multiclaude

**Tek bir Claude Code sohbetini, Claude hesaplarına yayılmış bir mühendis ekibine dönüştür.**

Sohbet projeyi planlar, her görevi doğru modele verir, görevleri paralel çalıştırır, bir hesabın limiti dolunca işi durdurmadan devam ettirir, sonunda kontrol edip rapor verir.

[![CI](https://github.com/Team1-Turkiye/multiclaude/actions/workflows/ci.yml/badge.svg)](https://github.com/Team1-Turkiye/multiclaude/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen)

[English](README.md) · **Türkçe**

</div>

---

```text
Sen:   Bir todo uygulaması yap: Postgres şeması, e-posta/şifre ile giriş, CRUD API ve temiz bir arayüz.
       multiclaude kullan.

Claude (sohbette teknik lider)
  Plan → 4 görev
   ▶ schema  [opus]         @ hesap-1
   ▶ docs    [haiku]        @ hesap-2
   ✓ schema  bitti (3dk)
   ▶ auth    [opus/high]    @ hesap-1
   ▶ api     [sonnet]       @ hesap-3
   ⛔ hesap-1 limiti doldu → auth başka hesapta devam edecek
   ⇄ auth oturumu hesap-1 → hesap-2 taşındı
   ▶ auth    [opus/high]    @ hesap-2 (devam)
   ✓ api, docs, auth bitti
  Kontrol → build ✓  typecheck ✓  testler ✓  güvenlik diff'i incelendi, 1 düzeltme yapıldı
  Final rapor → sohbette
```

## Neden?

Büyük bir işi tek bir Claude Code oturumunda yaptırmanın üç sorunu var:

- **İş sırayla ilerliyor.** Tek ajan projenin bütün parçalarını tek tek yapıyor.
- **Tek model ya pahalı ya yetersiz.** Her yerde Opus çok pahalı. Her yerde Sonnet ise güvenlik ve arayüz işlerinde risk.
- **Limit dolunca iş duruyor.** Hesabın limiti bitince oturum kesiliyor ve ilerleme orada kalıyor.

multiclaude üçünü de çözüyor. Projeyi sohbette anlatıyorsun. Sohbet işi bağımlılık grafiği olan görevlere bölüyor ve her görevi onu iyi yapabilecek en ucuz modele veriyor. Görevler giriş yapılmış tüm hesaplarında paralel çalışıyor. Bir hesap limite takılırsa görev, bütün konuşma geçmişiyle birlikte başka bir hesaba geçip **kaldığı yerden** devam ediyor.

## Nasıl çalışır?

```mermaid
flowchart LR
    U([Sen, Claude Code'da]) -->|"…multiclaude kullan"| L[Ana sohbet<br/>teknik lider]
    L -->|plan.json| E[multiclaude motoru]
    E --> W1[worker · opus<br/>hesap 1]
    E --> W2[worker · sonnet<br/>hesap 2]
    E --> W3[worker · sonnet<br/>hesap 3]
    W1 & W2 & W3 -->|JSON raporlar| E
    E -->|report.md| L
    L -->|build · test · diff incelemesi| L
    L -->|final rapor| U
```

1. **Plan.** Ana sohbet ([`skill/SKILL.md`](skill/SKILL.md)) bir plan yazıyor. Her görev için bağımlılıklar, görevin sahip olduğu dosyalar, model seviyesi ve tek başına yeterli bir talimat belirleniyor.
2. **Çalıştırma.** Motor ([`multiclaude.py`](multiclaude.py)) görev grafiğini sıraya koyuyor. Her görev, bir hesabın `CLAUDE_CONFIG_DIR`'i altında arka planda çalışan bir `claude -p` olarak koşuyor. İş, hesapların doluluğuna göre dağıtılıyor.
3. **Hesap değiştirme.** Limit hatasında o hesap bir süre dinlenmeye alınıyor. Oturum dosyası boştaki bir hesaba kopyalanıyor ve görev orada `--resume` ile devam ediyor.
4. **Kontrol ve rapor.** Ana sohbet build ve testleri çalıştırıyor, kritik diff'leri kendisi okuyor, küçük sorunları düzeltiyor ve final raporu sohbete yazıyor.

### Model seçimi

| Seviye | Ne için |
|---|---|
| **`opus`** | Güvenlik (giriş, oturum, yetki, ödeme, cüzdan, gizli anahtarlar), kaliteli arayüz/UX, mimari ve API sözleşmesi, zor algoritmalar, eşzamanlılık, çetrefilli hatalar, kod incelemesi. Kritik güvenlik işinde `"effort": "high"` ekle. |
| **`sonnet`** | İskelet kurulumu, CRUD, net bir şartnameye göre bağlantı işleri, config/CI, şartnameden test yazma, dokümantasyon, basit refactor, mevcut kalıbı izleyen ekranlar. |
| **`haiku`** | Önemsiz, mekanik düzenlemeler. |

### Hesaplar arası devam

Claude Code oturumları `$CLAUDE_CONFIG_DIR/projects/<klasör-adı>/<oturum-id>.jsonl` dosyasında tutuyor. Bu dosyayı başka bir hesabın klasörüne kopyalamak, o hesabın konuşmayı devam ettirmesi için yeterli. Worker'ın yazdığı dosyalar zaten ortak çalışma klasöründe duruyor. Motor her görevin oturum id'sini kendisi seçip worker başlamadan diske yazıyor. Her denemede diskteki duruma bakıyor: seçilen hesapta transkript varsa (hesap değiştiyse önce kopyalanıyor) worker `--resume` ile devam ediyor, yoksa aynı id ile yeni oturum açılıyor. Yani timeout, çökme veya `kill -9` oturumu kaybettirmiyor.

Limite takılan hesap, limit mesajındaki sıfırlanma saatine kadar (artı bir dakika) bekletiliyor. Mesajda saat yoksa `MULTICLAUDE_COOLDOWN` saniye bekliyor. Girişi düşmüş hesap o çalışma boyunca atlanıyor ve log tekrar nasıl giriş yapılacağını söylüyor. Aşırı yüklenmiş API, artan bir beklemeyle herhangi bir hesapta yeniden deneniyor ve hesabı beklemeye almıyor. Tüm hesaplar limitteyse motor bekleyip tekrar deniyor (`--no-wait` ile beklemek yerine çıkıyor). `multiclaude resume` işi sonradan, başka bir sohbetten bile devam ettirebiliyor.

Worker'lar kendi süreç grubunda çalışıyor. Timeout, Ctrl-C veya `kill` worker'ı ve başlattığı her şeyi durduruyor, yarım kalan çalışma devam ettirilebilir kalıyor.

### Token tasarrufu

- **Worker'lar hafif başlıyor.** MCP sunucusu, skill listesi, kullanıcı plugin'leri ve hook'ları yüklemiyorlar. Çok özelleştirilmiş kurulumlarda bu, worker başına on binlerce token tasarruf ediyor.
- **Worker'lar sabit biçimde rapor veriyor.** `--json-schema` ile kısa bir JSON rapor döndürüyorlar (`status`, `summary`, `files_changed`, `verification`, `notes`). Lider hiçbir zaman ham konuşma kaydı okumuyor.
- **Sadece gerçek işe worker açılıyor.** Skill, lidere küçük işler için worker açmamasını söylüyor, çünkü her worker'ın açılışı yaklaşık 20k token tutuyor. Planları da 3–8 görevde tutuyor.

## Hızlı başlangıç

**Gereksinimler:**
- [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI.
- Python 3.10+.
- Her biri kendi config klasöründe giriş yapılmış bir veya daha fazla hesap.

```bash
# 1. Her hesaba kendi klasöründe giriş yap
claude                                    # hesap 1 → ~/.claude
CLAUDE_CONFIG_DIR=~/.claude_2 claude      # hesap 2 → /login
CLAUDE_CONFIG_DIR=~/.claude_3 claude      # hesap 3 → /login

# 2. Kur
git clone https://github.com/Team1-Turkiye/multiclaude.git
cd multiclaude && ./install.sh

# 3. Kontrol et
multiclaude doctor            # CLI, hesaplar, girişler (her girişi gerçekten denemek için --probe ekle)
```

`install.sh` CLI'yi `~/.local/bin` klasörüne (`BIN_DIR=...` ile değiştirilebilir), skill'i de bulduğu her config klasörüne bağlıyor. Hesaplar `~/.claude` ve `~/.claude_*` olarak otomatik bulunuyor. Varsayılan hesap `~/.claude.json` ile tanınıyor (`CLAUDE_CONFIG_DIR` verilmediğinde CLI girişi buraya yazıyor), diğerleri `<klasör>/.claude.json` ile. Kendin seçmek istersen `MULTICLAUDE_ACCOUNTS=~/.claude,~/is-claude` kullan.

## Kullanım

### Sohbetten (önerilen)

Projende Claude Code'u aç ve işi anlat:

> Sipariş API'mız için bir admin paneli yap: rol tabanlı giriş, filtreli sipariş tablosu, CSV dışa aktarma ve denetim kaydı. multiclaude kullan.

Sohbet kısa bir plan tablosu gösteriyor, motoru arka planda çalıştırıyor, sonucu kontrol ediyor ve final raporu yazıyor. Bir şey yarıda kalırsa herhangi bir hesaptan **"multiclaude devam"** demen yeterli.

### CLI

```bash
multiclaude run plan.json        # bir planı çalıştır (bkz. examples/plan.json)
multiclaude status [run_dir]     # son (veya verilen) çalışmanın raporu
multiclaude watch [run_dir]      # çalışmayı bitene kadar canlı izle
multiclaude resume [run_dir]     # yarım kalan çalışmayı devam ettir
multiclaude accounts             # bulunan hesaplar
multiclaude doctor [--probe]     # çalıştırmadan önce kurulumu kontrol et
multiclaude --version
```

| Seçenek / ortam değişkeni | Varsayılan | Anlamı |
|---|---|---|
| `--parallel N` / `MULTICLAUDE_PARALLEL` | `4` | Aynı anda en çok kaç worker çalışsın |
| `--max-budget-usd N` / `MULTICLAUDE_MAX_BUDGET_USD` | yok | Kendi `max_budget_usd` değeri olmayan görevler için worker çağrısı başına harcama sınırı |
| `--timeout SANİYE` | `3600` | Görev denemesi başına |
| `--no-wait` | kapalı | Tüm hesaplar limitteyken beklemek yerine çık |
| `MULTICLAUDE_ACCOUNTS` | `~/.claude,~/.claude_*` | Kullanılacak config klasörleri |
| `MULTICLAUDE_COOLDOWN` | `900` | Limit mesajında sıfırlanma saati yoksa, limite takılan hesabın yeniden denenmeden önce bekleyeceği saniye |
| `MULTICLAUDE_RETRY_DELAY` | `30` | API aşırı yüklendiğinde görevin yeniden denenmeden önce bekleyeceği saniye (deneme sayısıyla çarpılır) |
| `MULTICLAUDE_CLAUDE_BIN` | `claude` | Çağrılacak CLI (testler sahte bir CLI kullanıyor) |

### Plan formatı

```json
{
  "name": "todo-app",
  "context": "Next.js 15 + TypeScript + Drizzle/Postgres. src/ yapısı. API {data|error} döndürüyor.",
  "tasks": [
    {"id": "schema", "title": "DB şeması + ortak tipler", "tier": "opus",
     "depends_on": [], "files": ["src/db/**", "src/types/**"],
     "prompt": "… `npx tsc --noEmit` geçince tamamdır."},
    {"id": "api", "title": "Todo CRUD API", "tier": "sonnet",
     "depends_on": ["schema"], "files": ["src/app/api/todos/**"],
     "prompt": "…"}
  ]
}
```

| Alan | Zorunlu | Açıklama |
|---|---|---|
| `id` | ✓ | Benzersiz görev id'si |
| `prompt` | ✓ | Kabul kriterleriyle birlikte, kendi başına anlaşılır talimat. Worker'lar senin sohbetini görmez. |
| `tier` | | `opus` · `sonnet` (varsayılan) · `haiku` |
| `effort` | | `low` · `medium` · `high` · `xhigh` · `max` |
| `depends_on` | | Önce bitmesi gereken görev id'leri. Özetleri bu worker'a iletilir. |
| `files` | | Bu görevin sahip olduğu yollar/glob'lar (`*`, `**` ve `?` çalışır, düz bir klasör adı altındaki her şeyi kapsar). Aynı anda çalışabilen iki görev aynı dosyaları sahiplenirse plan reddedilir. |
| `max_budget_usd` | | Tek bir worker çağrısı için, API-eşdeğeri dolar cinsinden harcama sınırı. Sınıra ulaşan görev başarısız olur ve yeniden denenmez. |
| `use_skills` | | `true` bu worker için Claude Code skill'lerini yeniden açar (varsayılan kapalı) |
| `title` | | Raporlarda gösterilir |

Plan, çalışmadan önce kontrol ediliyor: görev id'leri benzersiz olmalı, `depends_on` var olan görevleri göstermeli ve döngü oluşturmamalı, `tier` ile `effort` geçerli olmalı. Hatalı plan `Plan error:` mesajıyla durur ve hiçbir worker başlatmaz.

Her çalışma `.multiclaude/<zaman-damgası>-<ad>/` klasörüne yazıyor: `plan.json`, `state.json`, `report.md` ve `logs/` (her worker çağrısının tam çıktısı). Klasör kendini git'te yok sayıyor.

## Güvenlik

- **Worker'lar çalışma klasöründe `--permission-mode bypassPermissions` ile çalışıyor**, yani dosya düzenleyip komut çalıştırırken izin istemiyorlar. Talimatları gereği git geçmişine dokunamıyor ve kendi alanları dışındaki dosyaları düzenleyemiyorlar. Git kısmı zorunlu kılınıyor: `commit`, `reset`, `checkout`, `switch`, `restore`, `stash`, `clean`, `rebase`, `merge`, `cherry-pick`, `revert`, `pull` ve `push` worker'lara kapalı (`git -C . commit` gibi biçimler dahil). Bu bir koruma bariyeri, kum havuzu değil: worker git'e başka bir yoldan, örneğin bir betik üzerinden, yine de ulaşabilir. Kapsam sonradan kontrol ediliyor: worker'ın `files` alanı dışında bildirdiği dosyalar raporda işaretleniyor. Aynı anda çalışabilen iki görev aynı dosyaları sahiplenirse plan reddediliyor. `max_budget_usd` ile görev başına harcama sınırı konabiliyor. Yine de temiz bir commit'ten başla ve sadece güvendiğin repolarda kullan.
- **Otomatik commit atılmıyor.**
- **Raporlardaki maliyetler tahmin.** CLI'nin verdiği API-eşdeğeri rakamlar, gerçek fatura değil.
- **Sadece kullanma hakkın olan hesapları kullan**, örneğin kişisel ve iş hesapların. Kullanımının [Anthropic şartlarına](https://www.anthropic.com/legal) uyduğundan emin ol. Bu, bağımsız bir topluluk projesi; Anthropic ile bağlantısı yok ve Anthropic tarafından desteklenmiyor.

## SSS

<details>
<summary><b>Birden fazla hesaba ihtiyacım var mı?</b></summary>

Hayır. Tek hesapla da planlama, paralel worker'lar, model seçimi, doğrulama ve devam ettirilebilir çalışmalar var. Ek hesaplar kapasite ve yedekleme ekliyor.
</details>

<details>
<summary><b>Neden Claude Code'un yerleşik alt ajanları değil?</b></summary>

Alt ajanlar tek bir hesapta, tek bir oturumun içinde çalışıyor, yani aynı kullanım limitini paylaşıyorlar. multiclaude worker'ları ise ayrı başsız oturumlar: farklı hesaplarda çalışabiliyor ve hesaplar arasında taşınabiliyorlar.
</details>

<details>
<summary><b>İki worker aynı dosyayı düzenlerse ne olur?</b></summary>

Plan her göreve kendi `files` kapsamını veriyor ve motor, aynı anda çalışabilen görevlerin aynı dosyaları sahiplendiği bir planı reddediyor (kanıtlayabildiği çakışmaları buluyor, bu yüzden kapsamları net biçimde ayrı tut). Ortak dosyalar (tipler, şema, `package.json`) diğer görevlerin bağlı olduğu erken bir temel göreve girer. Worker'lara kapsamlarında kalmaları ve her istisnayı raporlarında belirtmeleri söyleniyor.
</details>

<details>
<summary><b>Git deposu olmayan klasörlerde çalışır mı?</b></summary>

Evet. Git sadece rapordaki değişiklik özetini göstermek için kullanılıyor.
</details>

## Katkı

Katkılarını bekliyoruz! Hata bildirimi, plan tarifleri, dokümantasyon, çeviri ve motor özellikleri işimize yarar. Test paketi sahte bir `claude` CLI kullanıyor, yani **geliştirmek için hiçbir hesaba ihtiyacın yok**:

```bash
python3 -m unittest discover -s tests -v
```

Detaylar için [CONTRIBUTING.md](CONTRIBUTING.md) dosyasına bak.

## Emeği geçenler

[**@xBrokkr**](https://github.com/xBrokkr) tarafından geliştirildi, [**Team1 Türkiye**](https://github.com/Team1-Turkiye) çatısı altında sürdürülüyor.

## Lisans

[MIT](LICENSE)
