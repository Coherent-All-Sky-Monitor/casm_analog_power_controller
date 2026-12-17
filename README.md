# CASM Analog Power Controller

A Flask-based HTTP request system for controlling power to the CASM analog chain through Sequent Microsystems 8-relay boards on Raspberry Pis.

## System Overview

**Two Stages:**
- **Main Server** - Routes requests to appropriate Pi (port 5000)
- **Raspberry Pis** - Control physical relay boards (port 5001 each)

**Hardware:**
- 47 switches total: CH1-4 (power over full chassis) + CH1A-K, CH2A-K, CH3A-K, CH4A-J (individual SNAPs)
- Sequent Microsystems 8-relay HAT boards
- **Deployment:** 2 Raspberry Pis, each with 3 relay boards
  - Pi 1: Controls Chassis 1 & 2 (3 boards)
  - Pi 2: Controls Chassis 3 & 4 (3 boards)

---

## Quick Start with Command Line Tool: CASM Analog Power Controller (CAPC) CLI

The easiest way to control switches is with the `capc` command-line tool:

```bash
# Make it accessible system-wide (optional) so you don't have to be in the project directory.
sudo cp capc /usr/local/bin/
sudo chmod +x /usr/local/bin/capc

# Or use directly from the CASM_ANALOG_POWER_CONTROLLER repo
./capc --help

# 4 Main Example Workflows:
./capc -n CH1A --on              # 1. Main server + switch name (-n tag for name)
./capc -s 1 -r 7 --on            # 2. Main server + HAT/relay number (-s tag for HAT) (-r tag for relay)
./capc -n CH1A --on -d           # 3. Pi direct + switch name
./capc -s 1 -r 7 --on -d -p <pi-ip>  # 4. Pi direct + HAT/relay number

# Get info
./capc --status                  # System status
./capc --list                    # List all switches
./capc -n CH1A                   # Get switch status
```

**Main reasons to use `capc` instead of curl commands?**
- Simpler syntax
- Auto-detects which Pi controls which switch

---

## SETUP:

### Step 1: Edit `main_config.yaml`

**Main Config Sets Up Full Configuration Across Main Server and Pis:**

```bash
# On your laptop
cd casm_analog_power_controller

# Edit main_config.yaml
nano main_config.yaml
```

**What to edit:**
- **Network to search** (`search_network`) - the network the Pis are on, if known. Leave blank to search every network the main server is on.
- **Pi MAC addresses** (`mac_address`) - the MAC of each Pi's Ethernet port (run `ip link` on the Pi). No IP addresses are configured anywhere.
- **Hardware specs** (`num_relay_hats`, `relays_per_hat`) per Pi (default is 3 HATs per pi with 8 relays per HAT)
- **Switch mappings** (`switch_mapping` section) for each Pi
  - Customize `{hat: X, relay: Y}` based on actual wiring

```bash
# Commit and push to GitHub
git add main_config.yaml
git commit -m "Configure system for deployment"
git push origin main
```

### Step 2: Deploy to Raspberry Pis

**Same steps for ALL Pis - they auto-configure based on MAC address!**

> **Note:** The Pis use username `casm` (not the default `pi`). Make sure both Pis have the same username for consistency.

> **Important:** Pis have WiFi/Bluetooth hardware **disabled** to prevent Radio Frequency Interference (RFI) with the radio telescope. WiFi is temporarily enabled ONLY for initial setup (to install dependencies), then disabled via sudo nano /boot/firmware/config.txt, dtoverlay=disable-wifi, dtoverlay=disable-bt, before deployment.

#### How the Pis and the Main Server Find Each Other

- **The network assigns each Pi an IP by DHCP.** Nobody sets or needs to know it, and it can change.
- **Each Pi identifies itself by its MAC address**, which never changes. It finds its MAC in `main_config.yaml` and loads that entry's chassis and switches.
- **The main server finds the Pis by MAC address.** It asks every address on the network on port 5001, and matches the MAC addresses that come back. If a Pi's IP changes, the server finds it again, usually within about two minutes.

**Requirements:**
- The Pis and the main server must be on the same network, or `search_network` must be set to a network the main server can reach.
- That network must have DHCP.
- Port 5001 must be open from the main server to the Pis.

**Choosing the network to search** (`search_network` in `main_config.yaml`):

| `search_network` | What the main server searches |
|------------------|-------------------------------|
| Blank (default) | Every network the main server is on |
| `"192.168.1.0/24"` (example) | Only that network |

Set it once you know which network the Pis are on, then restart the main server (`sudo docker compose up -d --build`). Only the main server uses it, so the Pis don't need to be updated.

The largest network you can set is `/20` (4094 addresses). If it is blank and the main server is on a larger network, the search covers the `/20` block around the main server's own address.

#### Initial Setup (ONE TIME per Pi)

The Pi needs internet for this. Connect it by Ethernet to a network with internet, or use WiFi and disable it at the end.

```bash
# 1. SSH to the Pi (hostname casm1 or casm2)
ssh casm@casm1.local

# 2. Enable I2C interface (REQUIRED for HAT communication)
sudo raspi-config nonint do_i2c 0

# 3. Clone repository
git clone https://github.com/Coherent-All-Sky-Monitor/casm_analog_power_controller.git
cd casm_analog_power_controller

# 4. Create virtual environment and install dependencies
python3 -m venv casmpower
source casmpower/bin/activate
pip3 install -r requirements.txt

# 5. Get this Pi's Ethernet MAC address (after link/ether, under eth0 or end0).
#    It must match mac_address for this Pi in main_config.yaml.
ip link

# 6. Create the service that starts the Pi server on boot
sudo nano /etc/systemd/system/pi_server.service
```

Paste this and save:

```ini
[Unit]
Description=CASM Pi Analog Power Controller Server (Flask API on Pi)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=casm
Group=casm
WorkingDirectory=/home/casm/casm_analog_power_controller
ExecStart=/home/casm/casm_analog_power_controller/casmpower/bin/python run_pi_server.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
# 7. Enable the service
sudo systemctl daemon-reload
sudo systemctl enable pi_server.service

# 8. Disable WiFi and Bluetooth (REQUIRED for RFI prevention)
sudo nano /boot/firmware/config.txt
# Add these lines at the end:
#   dtoverlay=disable-wifi
#   dtoverlay=disable-bt
sudo reboot

# 9. After reboot, SSH in over Ethernet and check the server
curl -s localhost:5001/api/status
```

#### Moving a Pi Off the Old Static IP Setup

Earlier versions set a static IP at boot. Remove that from any Pi that still has it, or it will ignore DHCP:

```bash
sudo systemctl disable set-static-ip.service
sudo rm /etc/systemd/system/set-static-ip.service /usr/local/bin/set_static_ip_nm.sh
sudo sed -i 's/ set-static-ip.service//' /etc/systemd/system/pi_server.service
sudo systemctl daemon-reload
sudo nmcli con mod "Wired connection 1" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns ""
sudo reboot
```

### Step 4: Start Main Server (Docker)

**Prerequisites:**
- A Linux computer on the same network as the Pis
- Docker installed ([Install Docker](https://docs.docker.com/get-docker/))
- Docker Compose installed (usually comes with Docker Desktop)

```bash
# On main server
git clone https://github.com/Coherent-All-Sky-Monitor/casm_analog_power_controller.git
cd casm_analog_power_controller

# Start main server with Docker Compose
sudo docker compose up -d --build

# Check logs
docker compose logs -f

# Check status
curl http://localhost:5000/api/status
```

**On a Mac (for testing):** Docker on a Mac can't see the local network, so run the server directly. Turn off AirPlay Receiver first, since it uses port 5000.
```bash
pip3 install -r requirements.txt
python3 run_main_server.py
```

**Docker Commands:**
```bash
# Stop server
docker-compose down

# Restart server
docker-compose restart

# Update after code changes
git pull
docker-compose down
docker-compose up -d --build

# View logs
docker-compose logs -f main_server
```

### Step 5: Test

```bash
# Check system status
curl http://main-server:5000/api/status

# Testing switch control:
# METHOD 1: Control by switch name via main server (RECOMMENDED)
curl -X POST http://main-server:5000/api/switch/CH1 \
  -H "Content-Type: application/json" \
  -d '{"state": 1}'

# METHOD 2: Control by relay number via main server
curl -X POST http://main-server:5000/api/relay/pi_1/0/1 \
  -H "Content-Type: application/json" \
  -d '{"state": 1}'

# METHOD 3: Control by switch name via Pi directly
curl -X POST http://<pi-ip>:5001/api/switch/CH1 \
  -H "Content-Type: application/json" \
  -d '{"state": 1}'

# METHOD 4: Control by relay number via Pi directly
curl -X POST http://<pi-ip>:5001/api/relay/0/1 \
  -H "Content-Type: application/json" \
  -d '{"state": 1}'

# Or open browser
# http://main-server:5000
```

---

## Configuration File

**ALL configuration is done in `main_config.yaml`** - one file for the whole system.

- Main server reads it to know which Pis to look for (by MAC address) and what they control
- Each Pi reads it and auto-detects its own section based on MAC address

### `main_config.yaml`

**Edit based on hardware design and each Pi's MAC address:**

```yaml
search_network:   # Blank = search every network. Or set one, such as "192.168.1.0/24"

raspberry_pis:
  pi_1:
    mac_address: "88:a2:9e:1d:93:ac"
    port: 5001
    chassis: [1, 2]
    description: "Pi 1 - Chassis 1 & 2"
    num_relay_hats: 3
    relays_per_hat: 8
    
    # All switch mappings for Chassis 1 & 2 (customize based on wiring)
    switch_mapping:
      # Chassis 1: 1 Full Chassis + 11 SNAPs
      CH1: {hat: 0, relay: 1}   # Relay 1 on HAT 0
      CH1A: {hat: 0, relay: 2}  # Relay 2 on HAT 0
      CH1B: {hat: 0, relay: 3}  # Relay 3 on HAT 0
      # ... CH1C through CH1K (relays 4-8 on HAT 0, then 1-4 on HAT 1)
      
      # Chassis 2: 1 Full Chassis + 11 SNAPs
      CH2: {hat: 1, relay: 5}   # Relay 5 on HAT 1
      CH2A: {hat: 1, relay: 6}  # Relay 6 on HAT 1
      # ... CH2B through CH2K (relays 7-8 on HAT 1, then 1-8 on HAT 2)
  
  pi_2:
    mac_address: "d8:3a:dd:c0:94:0d"
    port: 5001
    chassis: [3, 4]
    description: "Pi 2 - Chassis 3 & 4"
    num_relay_hats: 3
    relays_per_hat: 8
    
    # All switch mappings for Chassis 3 & 4
    switch_mapping:
      # Chassis 3: 1 Full Chassis + 11 SNAPs
      CH3: {hat: 0, relay: 1}   # Relay 1 on HAT 0
      CH3A: {hat: 0, relay: 2}  # Relay 2 on HAT 0
      # ... CH3B through CH3K (relays 3-8 on HAT 0, then 1-4 on HAT 1)
      
      # Chassis 4: 1 Full Chassis + 10 SNAPs (A-J, no K)
      CH4: {hat: 1, relay: 5}   # Relay 5 on HAT 1
      CH4A: {hat: 1, relay: 6}  # Relay 6 on HAT 1
      # ... CH4B through CH4J (relays 7-8 on HAT 1, then 1-7 on HAT 2)

status_check_interval: 30
request_timeout: 5
```

### How Pis Auto-Configure

**Each Pi automatically finds its configuration:**

1. Pi boots up and reads its own MAC address (e.g., `88:a2:9e:1d:93:ac`)
2. Pi loads `main_config.yaml` from the repo
3. Pi searches for the entry with matching `mac_address`
4. Pi extracts its configuration:
   - `pi_id` (e.g., `pi_1`)
   - `num_relay_hats`, `relays_per_hat`
   - `switch_mapping` (all switch-to-relay mappings)
5. Pi is fully configured

**Minimal Configuration on Pis:** `git pull`. There is no IP to set.

**Important:** 
- **All Configuration Happens Through Main** - `main_config.yaml`
- **HAT numbers** are 0-based (0, 1, 2 for 3 HATs)
- **Relay numbers** are 1-based (1-8)
- **Switch mapping is NOT sequential** - must match physical wiring
- **`type`** is `megapack` or `snap`, and **`wiring`** is `normally_open` or `normally_closed`. For example: `CH1A: {hat: 0, relay: 1, type: snap, wiring: normally_closed}`. If omitted, names without a letter are treated as normally open megapacks and the rest as normally closed SNAPs.

---

## Usage

### Webpage Front End

Open browser:
- Main server: `http://<main-server-ip>:5000`
- Individual Pi: `http://<pi-ip>:5001`

Buttons show **power**, not relay state. Green is Power On, red is Power Off, and gray is Unknown (the Pi or relay could not be read).

| Switch | Wiring | Relay off (default) | Relay on |
|--------|--------|---------------------|----------|
| SNAPs (`CH1A` etc.) | Normally closed | Power On | Power Off |
| Megapack (`CH1`-`CH4`) | Normally open | Power Off | Power On |

- Click a switch to change its power.
- **Turn On All SNAPs** and **Turn Off All SNAPs** apply to one chassis and never change its megapack.
- A SNAP only receives power while its chassis megapack is also on.
- The API and `capc` use **relay state**: `capc -n CH1A --on` turns the relay on, which cuts CH1A's power.

After changing the main server page, rebuild it with `docker compose up -d --build`.

### Using the `capc` CLI Tool

The `capc` (CASM Analog Power Controller) command-line tool provides a user-friendly interface to control switches.

**Installation:**
```bash
# Make it accessible system-wide
sudo cp capc /usr/local/bin/
sudo chmod +x /usr/local/bin/capc

# Or use from repo
./capc --help
```

**4 Control Workflows:**

| Mode | Command | Description |
|------|---------|-------------|
| **1** | `capc -n CH1A --on` | Switch name → Main Server |
| **2** | `capc -s 1 -r 7 --on` | HAT/Relay → Main Server |
| **3** | `capc -n CH1A --on -d` | Switch name → Pi Direct |
| **4** | `capc -s 1 -r 7 --on -d -p <pi-ip>` | HAT/Relay → Pi Direct |

**Common Commands:**
```bash
# Control switches by name (RECOMMENDED)
capc -n CH1 --on                # Megapack 1 relay ON = power on (via main server)
capc -n CH1A --off              # SNAP CH1A relay OFF = power on
capc -n CH2 --on -d             # Megapack 2 relay ON = power on (Pi direct)

# Control by hardware location (HAT/relay)
capc -s 1 -r 7 --on             # HAT 1, Relay 7 ON (via main server)
capc -s 2 -r 3 --off -d -p <pi-ip>  # HAT 2, Relay 3 OFF (Pi direct)

# Get information
capc --status                   # Show system status
capc --list                     # List all switches
capc --list -d -p <pi-ip>       # List switches from Pi
capc -n CH1A                    # Get status of CH1A

# Direct Pi access (specify IP)
capc -n CH1A --on -d -p <pi-ip>
```

**How curl Commands Map to capc:**

```bash
# curl → capc
curl -X POST http://localhost:5000/api/switch/CH1A -d '{"state": 1}'
capc -n CH1A --on

curl -X POST http://localhost:5000/api/relay/1/7 -d '{"state": 1}'
capc -s 1 -r 7 --on

curl -X POST http://<pi-ip>:5001/api/switch/CH1A -d '{"state": 1}'
capc -n CH1A --on -d

curl -X POST http://<pi-ip>:5001/api/relay/1/7 -d '{"state": 1}'
capc -s 1 -r 7 --on -d -p <pi-ip>
```

**Why use `capc`?**
- Simpler syntax (no JSON formatting)
- Auto-detects which Pi controls which switch
- Clear success/error messages
- Less typing than curl
- Built-in help: `capc --help`

---

### Command Line Using Curl Commands

If you prefer curl or need to integrate with other tools, all functionality is available via REST API.

#### 4 Control Methods

| Method | Target | Control Type | Endpoint Example | 
|--------|--------|--------------|------------------|
| **1** | Main Server | Switch Name | `POST /api/switch/CH1` |
| **2** | Main Server | HAT/Relay | `POST /api/relay/1/7` |
| **3** | Pi Direct | Switch Name | `POST http://pi-ip:5001/api/switch/CH1` |
| **4** | Pi Direct | HAT/Relay | `POST http://pi-ip:5001/api/relay/1/7` |

---

**METHOD 1: Switch Name → Main Server (RECOMMENDED)**
- Uses logical names (CH1, CH1A, etc.)
- Main server handles routing and mapping
- Best for normal operations

**METHOD 2: Relay Number → Main Server**
- Direct hardware control via main server
- Specify Pi ID, HAT, and relay number

**METHOD 3: Switch Name → Pi Directly**
- Bypass main server entirely
- Pi has switch mappings loaded from `main_config.yaml`

**METHOD 4: Relay Number → Pi Directly**
- Bypass main server entirely
- Lowest-level hardware control

**Monitor system:**
```bash
# Check all Pis status
curl http://main-server:5000/api/status

# List all switches
curl http://main-server:5000/api/switch/list

# Get chassis switches
curl http://main-server:5000/api/switch/chassis/1
```

**Direct Pi access (bypasses main server):**
```bash
curl -X POST http://<pi-ip>:5001/api/switch/CH1 -d '{"state": 1}'
```

---

## API Reference

### Switch Control With Switch Name
- `POST /api/switch/<name>` - Set switch state (`{"state": 0 or 1}`)
- `GET /api/switch/<name>` - Get switch state
- `GET /api/switch/list` - List all switches
- `GET /api/switch/chassis/<num>` - Get chassis switches (1-4)

### System Monitoring
- `GET /api/status` - System status (all Pis)
- `GET /api/pis` - List all configured Pis

### Switch Control With Relay Number
- `POST /api/relay/<hat>/<relay>` - Set relay (`{"state": 0 or 1}`)
- `GET /api/relay/<hat>/<relay>` - Get relay state
- `GET /api/relay/hat/<hat>` - Get all relays in HAT

**Switch Names:**
- Chassis: `CH1`, `CH2`, `CH3`, `CH4`
- Individual SNAPs and BACboards: `CH1A-K`, `CH2A-K`, `CH3A-K`, `CH4A-J`
- Case-insensitive (`CH1` = `ch1`)

---

## Deployment Architecture

### Two-Pi Deployment (Production Setup)

**Hardware:** 2 Raspberry Pis, each with 3 relay boards (daughterboards)
- Pi #1: Controls Chassis 1 & 2 (3 boards, 24 relays)
- Pi #2: Controls Chassis 3 & 4 (3 boards, 24 relays)

**Main server config (`main_config.yaml`):**
```yaml
raspberry_pis:
  pi_1:
    mac_address: "88:a2:9e:1d:93:ac"
    port: 5001
    chassis: [1, 2]
    description: "Pi 1 - Chassis 1 & 2"
  
  pi_2:
    mac_address: "d8:3a:dd:c0:94:0d"
    port: 5001
    chassis: [3, 4]
    description: "Pi 2 - Chassis 3 & 4"

status_check_interval: 30
request_timeout: 5
```

**Pi #1 config (`main_config.yaml`):**
```yaml
pi_id: "pi_1"
chassis: [1, 2]
num_relay_hats: 3
relays_per_hat: 8

# Example switch mapping (customize for your wiring!)
switch_mapping:
  CH1: {hat: 0, relay: 0}
  CH1A: {hat: 0, relay: 1}
  CH1B: {hat: 0, relay: 2}
  # ... add all switches for chassis 1 & 2
```

**Pi #2 config (`main_config.yaml`):**
```yaml
pi_id: "pi_2"
chassis: [3, 4]
num_relay_hats: 3
relays_per_hat: 8

switch_mapping:
  CH3: {hat: 0, relay: 0}
  CH3A: {hat: 0, relay: 1}
  CH3B: {hat: 0, relay: 2}
  # ... add all switches for chassis 3 & 4
```

**Why Two Pis:**
- **Redundancy** - Chassis 1-2 stay operational if Pi 2 fails
- **Load distribution** - 24 relays per Pi instead of 48
- **Easier wiring** - Shorter cable runs from Pi to daughterboards
- **Modular** - Can test/debug one chassis pair at a time

**Important Notes:**
- Each Pi gets its IP by **DHCP** and is identified by **MAC address**
- **No internet/WiFi** during operation (RFI protection for radio telescope)
- Switch mappings are **non-sequential** - relay 0 and 7 might control chassis power!

---

## Auto-Configuration System

The system automatically detects which Pi's configuration to use based on the Pi's MAC address in `main_config.yaml`.

### How It Works:

1. **Each Pi has a unique MAC address** (built into its Ethernet port)
2. **All Pis have the same repo** with `main_config.yaml`
3. **Pi reads its own MAC** and finds its entry in `main_config.yaml`
4. **Single source of truth** - All configs centralized in one file

### Config File:

```
casm_analog_power_controller/
└── main_config.yaml  # Single config file for all Pis
```

The `main_config.yaml` file contains entries for all Pis:

```yaml
raspberry_pis:
  pi_1:
    mac_address: "88:a2:9e:1d:93:ac"
    chassis: [1, 2]
    switch_mapping: {...}
  pi_2:
    mac_address: "d8:3a:dd:c0:94:0d"
    chassis: [3, 4]
    switch_mapping: {...}
```

### How Pi Auto-Configures:

**Each Pi automatically finds its configuration:**

1. Pi boots up and reads its own MAC address (e.g., `88:a2:9e:1d:93:ac`)
2. Pi loads `main_config.yaml` from the repo
3. Pi searches for the entry with matching `mac_address`
4. Pi extracts its configuration:
   - `pi_id` (e.g., `pi_1`)
   - `num_relay_hats`, `relays_per_hat`
   - `switch_mapping` (all switch-to-relay mappings)
5. Pi is fully configured

**Minimal Configuration on Pis:** `git pull`. There is no IP to set.

### Benefits:

- **Single config file** - All Pis configured in `main_config.yaml`  
- **Auto-detection** - Pi automatically finds its config by MAC address  
- **Version control** - Centralized config in git  
- **Easy updates** - Edit `main_config.yaml` and push, Pis auto-configure  
- **No per-Pi files** - One config for all Pis

---

## Key Features

- **Scalable** - 1 to N Pis, add/remove by editing config  
- **Unified API** - Same commands regardless of Pi count  
- **Status Monitoring** - Know when Pis are down  
- **Flexible** - Any chassis distribution  
- **Web + CLI** - Browser UI or curl commands  
- **Pi Agnostic** - Same code on all Pis  
- **Auto-Configuration** - Pis detect their role based on MAC address

---

## Important Notes

- **Keep the Pis and main server on the same network**, with DHCP
- **Username consistency**: Both Pis should use username `casm` (not default `pi`) for easier management
- **Check status** before experiments
- **HAT numbers are local** on each Pi (always start at 0)
- **Each chassis** can only be controlled by ONE Pi

### Setting Up Username on Raspberry Pi


**Why `casm` username?** Consistent username across all Pis makes management easier and matches the project name.

---

## Docker Deployment

### Main Server (Dockerized)

**The main server runs in Docker for:**
- Consistent environment across different OS
- Easy deployment and updates
- Automatic restart on crash
- Isolated from system dependencies

**Files:**
- `Dockerfile` - Main server container image
- `docker-compose.yml` - Orchestration config
- `.dockerignore` - Files to exclude from container

**Architecture:**
```
Host Machine (laptop/OVRO server)
    ↓
Docker Container (casm_main_server)
    ├── Python 3.11
    ├── Flask + dependencies
    ├── main_server/ code
    └── main_config.yaml (mounted from host)
    ↓
Pis via Ethernet (found by MAC address)
```

**Data Persistence:**
- `./data/status_history.db` - Status check logs (mounted volume)
- `./main_config.yaml` - Configuration (mounted read-only)

**Deployment:**
```bash
# First time
docker-compose up -d

# Updates
git pull
docker-compose up -d --build

# View logs
docker-compose logs -f
```

### Raspberry Pis (Native - No Docker)

**Pis run native (non-containerized) because:**
- Docker adds complexity for hardware access
- Direct I2C access to relay HATs
- Lower resource overhead
- Easier debugging

**Deployment:**
- Systemd service for auto-start
- Direct hardware access via I2C
- See Step 2 in SETUP for Pi deployment

---

## Files

```
casm_analog_power_controller/
├── Dockerfile             # Main server container image
├── docker-compose.yml     # Docker orchestration
├── .dockerignore          # Docker build exclusions
├── hardware/              # Pi server code (runs natively on Pis)
├── main_server/           # Main coordinator code (runs in Docker); discovery.py finds the Pis
├── simulation/            # Simulator of relay switch
├── run_pi_server.py       # Start Pi server (on Pis)
├── run_main_server.py     # Start main server (in Docker container)
├── run_simulation.py      # Start simulator
├── main_config.yaml       # Single config file for entire system
└── requirements.txt       # Python dependencies
```

---

## Resources

- [lib8relind GitHub](https://github.com/SequentMicrosystems/8relind-rpi) - Hardware library
- [Sequent Microsystems](https://sequentmicrosystems.com/) - Board manufacturer
- [Flask Documentation](https://flask.palletsprojects.com/) - Web framework

---

## License

See LICENSE file for details.
