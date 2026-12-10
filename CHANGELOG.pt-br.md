# Changelog

Todas as mudanças notáveis neste projeto serão documentadas neste arquivo.

## [1.0.8] - 2026-12-10

### Corrigido

- rest glow armed in WLED before the sleep, fades on wake and around Kyty games
- rest glow shows orange reliably instead of WLED's rainbow fallback

## [1.0.7] - 2026-12-10

### Adicionado

- PS5-style rest glow while asleep and blue-to-white bar for Kyty games

## [1.0.6] - 2026-12-10

### Corrigido

- sleep/wake animation turns the bar off while the system sleeps

## [1.0.5] - 2026-08-28

### Corrigido

- auto-rebuild kernel module on vermagic mismatch, hold LEDs on after boot

## [1.0.4] - 2026-08-13

### Adicionado

- configurable temp thresholds, VU meter modes/directions/colors, smoother animations

## [1.0.3] - 2026-08-12

### Alterado

- optimize main loop to prevent stuttering under CPU load

## [1.0.2] - 2026-08-11

### Corrigido

- WLED boot preset config and non-blocking power on

## [1.0.1] - 2026-08-11

### Adicionado

- WLED power on/off via HTTP on boot and shutdown
- auto-configure WLED boot rainbow preset during install

### Corrigido

- install steam_effects.py alongside led_server.py

## [1.0.0] - 2026-08-09

### Adicionado

- Lançamento inicial
- Bridge UDP realtime para WLED usando protocolo DRGB (porta 21324)
- Lê snapshots de LED do `/dev/valve-leds-shim` (módulo kernel valve-leds-shim)
- Remapeia 17 LEDs de origem para comprimento configurável da fita (1-17)
- Renderização no servidor dos efeitos de LED do Steam Deck:
  - Manual (cor estática)
  - Rainbow (matizes ciclando por LED)
  - Breath (brilho pulsante)
  - Patrol (luz ping-pong)
  - Factory (cores complementares alternadas)
  - Demo (cicla por todos os efeitos)
- Recursos de overlay:
  - Temperatura: barra de cor amarelo→vermelho baseada na temp CPU/GPU
  - Notificações: flash em conquistas/mensagens do Steam via DBus
  - Áudio reativo: medidor VU pelo PipeWire/PulseAudio
- Animações:
  - Boot: sweep do centro para fora em azul Steam
  - Shutdown: fade das bordas para o centro
  - Suspend: fade lento para preto
  - Resume: sweep rápido do centro para fora
- Descoberta automática de dispositivos WLED (mDNS + scan de subnet)
- Configuração via `/etc/steamos-led-wled.conf`
- Instalador interativo com gerenciamento de dependências (SteamOS, Arch, Debian, Fedora)
- Serviço systemd com auto-restart
- Script de desinstalação
- Integração com plugin Decky Loader (Toolkit SteamOS Control)
