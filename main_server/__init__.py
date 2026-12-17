from flask import Flask, jsonify, request, render_template
import yaml
import requests
from pathlib import Path
import time
from threading import Thread, Lock
import sqlite3
from datetime import datetime
import json

from .discovery import find_pis, parse_search_network

# Load main server configuration
def load_config():
    """Load configuration from main_config.yaml"""
    config_path = Path(__file__).parent.parent / 'main_config.yaml'
    
    if not config_path.exists():
            raise FileNotFoundError(
                f"Main server config not found at {config_path}. "
                "Please create main_config.yaml with Raspberry Pi MAC addresses."
            )
    
    try:
        with open(config_path, 'r') as f:
            config = yaml.safe_load(f)
            print(f"Loaded main server config from {config_path}")
            return config
    except Exception as e:
        raise Exception(f"Error loading config: {e}")

# Load configuration
CONFIG = load_config()
RASPBERRY_PIS = CONFIG.get('raspberry_pis', {})
STATUS_CHECK_INTERVAL = CONFIG.get('status_check_interval', 30)
REQUEST_TIMEOUT = CONFIG.get('request_timeout', 5)

SEARCH_NETWORK = parse_search_network(CONFIG.get('search_network'))  # None = every local network
SEARCH_INTERVAL = 60  # Minimum seconds between network searches while a Pi is missing


def check_mac_addresses():
    """Every Pi needs its own MAC address, since that is how the server finds it"""
    macs = [str(pi.get('mac_address', '')).lower() for pi in RASPBERRY_PIS.values()]
    if '' in macs or len(set(macs)) != len(macs):
        raise ValueError(
            f"\nERROR: Every Pi in main_config.yaml needs a different mac_address\n"
            f"Got: {dict(zip(RASPBERRY_PIS, macs))}"
        )

check_mac_addresses()

# Current IP address of each Pi, or None while it can't be reached.
# Filled in by the status thread.
pi_ips = {pi_id: None for pi_id in RASPBERRY_PIS}


def get_pi_url(pi_id):
    """Get a Pi's current base URL, or None while it can't be reached"""
    ip = pi_ips[pi_id]
    return f"http://{ip}:{RASPBERRY_PIS[pi_id].get('port', 5001)}" if ip else None


# Status cache
pi_status_cache = {}
pi_status_lock = Lock()

# Initialize status logging database
def init_status_db():
    """Create SQLite database for status check history"""
    db_path = Path(__file__).parent.parent / 'status_history.db'
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    # Create status_checks table if it doesn't exist
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS status_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            datetime TEXT NOT NULL,
            pi_id TEXT NOT NULL,
            status TEXT NOT NULL,
            chassis_list TEXT,
            error_msg TEXT,
            response_time_ms REAL,
            pi_response TEXT
        )
    ''')
    
    # Add chassis_list column if it doesn't exist (migration for existing databases)
    try:
        cursor.execute('ALTER TABLE status_checks ADD COLUMN chassis_list TEXT')
    except sqlite3.OperationalError:
        pass  # Column already exists
    
    conn.commit()
    conn.close()
    print(f"Status logging database initialized: {db_path}")

# Initialize database on module load
init_status_db()

def log_status_check(pi_id, status, chassis_list=None, error_msg=None, response_time_ms=None, pi_response=None):
    """Log a status check result to the database"""
    db_path = Path(__file__).parent.parent / 'status_history.db'
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    timestamp = time.time()
    datetime_str = datetime.fromtimestamp(timestamp).isoformat()
    
    # Extract chassis_list from pi_response if available
    if pi_response and isinstance(pi_response, dict):
        chassis_list = pi_response.get('chassis_controlled', chassis_list)
    
    # Store chassis_list as JSON string if it's a list
    if chassis_list and isinstance(chassis_list, (list, dict)):
        chassis_list = json.dumps(chassis_list)
    
    # Store pi_response as JSON string if provided
    if pi_response and isinstance(pi_response, dict):
        pi_response = json.dumps(pi_response)
    
    cursor.execute('''
        INSERT INTO status_checks 
        (timestamp, datetime, pi_id, status, chassis_list, error_msg, response_time_ms, pi_response)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (timestamp, datetime_str, pi_id, status, chassis_list, error_msg, response_time_ms, pi_response))
    
    conn.commit()
    conn.close()


def get_switch_info(switch_name, position):
    """
    Get a switch's type and wiring from its main_config.yaml entry.

    wiring says how relay state relates to power:
        normally_closed: relay off = power on (SNAPs)
        normally_open:   relay off = power off (megapack)

    Entries without these fields fall back to the naming convention:
    no letter (CH1) is a megapack, a letter (CH1A) is a SNAP.
    """
    is_megapack = switch_name[-1].isdigit()
    switch_type = position.get('type', 'megapack' if is_megapack else 'snap')
    wiring = position.get('wiring', 'normally_open' if switch_type == 'megapack' else 'normally_closed')

    if switch_type not in ('megapack', 'snap') or wiring not in ('normally_open', 'normally_closed'):
        raise ValueError(
            f"\nERROR: Invalid type or wiring for '{switch_name}' in main_config.yaml\n"
            f"type must be megapack or snap, wiring must be normally_open or normally_closed\n"
            f"Got: {position}"
        )

    return {'type': switch_type, 'wiring': wiring}


class PiRouter:
    """Routes switch requests to the appropriate Raspberry Pi with relay mappings"""
    
    def __init__(self, pi_config):
        """
        Initialize the router with Pi configuration.
        
        Args:
            pi_config: Dictionary of Pi configurations from main_config.yaml
        """
        self.pi_config = pi_config
        self._build_switch_mappings()
    
    def _build_switch_mappings(self):
        """Build mappings from switch names to Pi IDs AND relay positions"""
        self.switch_to_pi = {}  # switch_name -> pi_id
        self.switch_to_relay = {}  # switch_name -> {pi_id, hat, relay}
        self.chassis_to_pi = {}  # chassis_num -> pi_id
        self.switch_info = {}  # switch_name -> {type, wiring}
        
        for pi_id, pi_data in self.pi_config.items():
            # Map each chassis to this Pi
            for chassis_num in pi_data.get('chassis', []):
                self.chassis_to_pi[chassis_num] = pi_id
            
            # Map each switch to its Pi and relay position
            for switch_name, relay_pos in pi_data.get('switch_mapping', {}).items():
                self.switch_to_pi[switch_name.upper()] = pi_id
                self.switch_to_relay[switch_name.upper()] = {
                    'pi_id': pi_id,
                    'hat': relay_pos.get('hat'),
                    'relay': relay_pos.get('relay')
                }
                self.switch_info[switch_name.upper()] = get_switch_info(switch_name.upper(), relay_pos)
    
    def get_relay_info(self, switch_name):
        """
        Get complete relay information for a switch (Pi ID, HAT, relay).
        
        Args:
            switch_name: Logical switch name (e.g., 'CH1', 'CH1A')
        
        Returns:
            dict: {'pi_id': str, 'hat': int, 'relay': int} or None
        """
        return self.switch_to_relay.get(switch_name.upper())
    
    def get_pi_for_switch(self, switch_name):
        """
        Get the Pi ID for a given switch name.
        
        Args:
            switch_name: Switch name like 'CH1', 'CH1A', etc.
        
        Returns:
            str: Pi ID, or None if not found
        """
        return self.switch_to_pi.get(switch_name.upper())
    
    def get_pi_for_chassis(self, chassis_num):
        """
        Get the Pi ID for a given chassis number.
        
        Args:
            chassis_num: Chassis number (1-4)
        
        Returns:
            str: Pi ID, or None if not found
        """
        return self.chassis_to_pi.get(chassis_num)
    
    def get_all_switches(self):
        """Get list of all valid switch names across all Pis"""
        return sorted(self.switch_to_pi.keys())


# Global router instance
router = PiRouter(RASPBERRY_PIS)


def forward_to_pi(pi_id, endpoint, method='GET', data=None, timeout=None):
    """
    Forward an HTTP request to a Raspberry Pi.
    
    Args:
        pi_id: Which Pi to send to (e.g., 'pi_1')
        endpoint: API endpoint (e.g., '/api/switch/CH1')
        method: HTTP method ('GET' or 'POST')
        data: JSON data for POST requests
        timeout: Request timeout in seconds
    
    Returns:
        tuple: (response_json, status_code) or (error_dict, error_code)
    """
    if timeout is None:
        timeout = REQUEST_TIMEOUT
    
    pi_url = get_pi_url(pi_id)
    if pi_url is None:
        return {
            'error': f'{pi_id} has not been found on the network',
            'pi_id': pi_id,
            'suggestion': 'Check its power and Ethernet. The server keeps searching for it.'
        }, 503
    
    full_url = f"{pi_url}{endpoint}"
    
    try:
        if method == 'GET':
            response = requests.get(full_url, timeout=timeout)
        elif method == 'POST':
            response = requests.post(full_url, json=data, timeout=timeout)
        else:
            return {'error': f'Unsupported method: {method}'}, 400
        
        # Return the Pi's response
        try:
            return response.json(), response.status_code
        except:
            return {'response': response.text}, response.status_code
            
    except requests.exceptions.Timeout:
        return {
            'error': f'Request to {pi_url} timed out after {timeout}s',
            'pi_url': pi_url
        }, 504
    except requests.exceptions.ConnectionError:
        return {
            'error': f'Could not connect to Pi at {pi_url}',
            'pi_url': pi_url,
            'suggestion': 'Check if Pi is online and accessible'
        }, 503
    except Exception as e:
        return {
            'error': f'Failed to communicate with Pi: {str(e)}',
            'pi_url': pi_url
        }, 500


def check_pi(pi_id, ip):
    """
    Check the Pi at this IP and record its status.
    
    The Pi is only online if the MAC address it reports is the right one, so
    a different device that took over this IP is never mistaken for it.
    
    Returns:
        bool: True if this is the right Pi and it is online
    """
    pi_data = RASPBERRY_PIS[pi_id]
    start_time = time.time()
    pi_response = None
    error_msg = None
    
    if ip is None:
        error_msg = 'Not found on the network'
    else:
        try:
            response = requests.get(
                f"http://{ip}:{pi_data.get('port', 5001)}/api/status",
                timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            pi_response = response.json()
            mac = pi_response.get('mac_address')
            if mac != pi_data['mac_address'].lower():
                error_msg = f'Device at {ip} has MAC address {mac}, not {pi_data["mac_address"]}'
                pi_response = None
        except Exception as e:
            error_msg = str(e)
    
    online = error_msg is None
    pi_ips[pi_id] = ip if online else None
    
    status = {
        'status': 'online' if online else 'offline',
        'last_check': time.time(),
        'pi_url': get_pi_url(pi_id)
    }
    if online:
        status['response'] = pi_response
    else:
        status['error'] = error_msg
    with pi_status_lock:
        pi_status_cache[pi_id] = status
    
    log_status_check(pi_id, status['status'], error_msg=error_msg,
                     response_time_ms=(time.time() - start_time) * 1000, pi_response=pi_response)
    return online


def check_pi_status():
    """Background task to find the Pis and periodically check their status"""
    last_ips = {pi_id: None for pi_id in RASPBERRY_PIS}
    last_search = None
    
    while True:
        try:
            # Try each Pi's last address first, then search for any that are missing
            missing = [pi_id for pi_id in RASPBERRY_PIS if not check_pi(pi_id, last_ips[pi_id])]
            
            if missing and (last_search is None or time.monotonic() - last_search >= SEARCH_INTERVAL):
                last_search = time.monotonic()
                found = find_pis({
                    pi_id: (RASPBERRY_PIS[pi_id]['mac_address'].lower(), RASPBERRY_PIS[pi_id].get('port', 5001))
                    for pi_id in missing
                }, SEARCH_NETWORK)
                for pi_id, ip in found.items():
                    last_ips[pi_id] = ip
                    check_pi(pi_id, ip)
                    
        except Exception as e:
            print(f"Error in status check thread: {e}")
        
        time.sleep(STATUS_CHECK_INTERVAL)


def create_app():
    app = Flask(__name__)
    
    # Start status monitoring thread
    status_thread = Thread(target=check_pi_status, daemon=True)
    status_thread.start()

    @app.route('/')
    def index():
        """Render the web UI showing all relay states"""
        return render_template('index.html')
    
    @app.route('/api/status', methods=['GET'])
    def status_check():
        """Status check endpoint showing status of main server and all Pis"""
        with pi_status_lock:
            pi_statuses = dict(pi_status_cache)
        
        # Merge config data with status data
        merged_statuses = {}
        for pi_id, pi_config in RASPBERRY_PIS.items():
            status_data = pi_statuses.get(pi_id, {'status': 'unknown'})
            merged_statuses[pi_id] = {
                'ip_address': pi_ips[pi_id],
                'mac_address': pi_config.get('mac_address'),
                'port': pi_config.get('port', 5001),
                'chassis': pi_config.get('chassis', []),
                'description': pi_config.get('description', ''),
                **status_data  # Merge in status, last_check, error, response, etc.
            }
            # Add response data if available
            if status_data.get('response'):
                pi_response = status_data['response']
                merged_statuses[pi_id]['total_switches'] = pi_response.get('total_switches')
                merged_statuses[pi_id]['response_time'] = (time.time() - status_data.get('last_check', time.time())) * 1000
        
        all_online = all(
            pi.get('status') == 'online' 
            for pi in merged_statuses.values()
        )
        
        return jsonify({
            'main_server_status': 'online',
            'all_pis_online': all_online,
            'raspberry_pis': merged_statuses,
            'total_pis': len(RASPBERRY_PIS),
            'total_switches': len(router.get_all_switches())
        })
    
    # ========== Switch Name Based API Endpoints ==========
    
    @app.route('/api/switch/<switch_name>', methods=['GET'])
    def get_switch_state(switch_name):
        """Get the state of a switch by its logical name (e.g., CH1, CH1A)"""
        pi_id = router.get_pi_for_switch(switch_name)
        
        if pi_id is None:
            return jsonify({
                'error': f'Invalid switch name: {switch_name}',
                'valid_switches': router.get_all_switches()
            }), 400
        
        response, status_code = forward_to_pi(
            pi_id,
            f'/api/switch/{switch_name}',
            method='GET'
        )
        
        return jsonify(response), status_code
    
    @app.route('/api/switch/<switch_name>', methods=['POST'])
    def set_switch_state(switch_name):
        """Set the state of a switch by its logical name"""
        relay_info = router.get_relay_info(switch_name)
        
        if relay_info is None:
            return jsonify({
                'error': f'Invalid switch name: {switch_name}',
                'valid_switches': router.get_all_switches()
            }), 400
        
        data = request.get_json()
        if data is None or 'state' not in data:
            return jsonify({'error': 'Missing state in request body'}), 400
        
        # Send complete relay instruction to Pi (hat, relay, state)
        pi_data = {
            'pi_id': relay_info['pi_id'],
            'switch_name': switch_name.upper(),
            'hat': relay_info['hat'],
            'relay': relay_info['relay'],
            'state': data['state']
        }
        
        response, status_code = forward_to_pi(
            relay_info['pi_id'],
            f'/api/relay/control',  # New endpoint on Pi that accepts full instructions
            method='POST',
            data=pi_data
        )
        
        return jsonify(response), status_code
    
    # ========== Direct Relay Control via Main Server ==========
    
    @app.route('/api/relay/<pi_id>/<int:hat>/<int:relay>', methods=['POST'])
    def control_relay_by_number(pi_id, hat, relay):
        """
        Control a relay by Pi ID, HAT number, and relay number through main server.
        This allows direct hardware control without knowing switch names.
        
        Args:
            pi_id: Pi identifier (e.g., 'pi_1', 'pi_2')
            hat: HAT number (0-based, e.g., 0, 1, 2)
            relay: Relay number (1-based, e.g., 1-8)
        
        Body:
            {"state": 0 or 1}
        
        Example:
            POST /api/relay/pi_1/0/1 with {"state": 1}
            -> Controls Pi 1, HAT 0, Relay 1 (turns ON)
        """
        # Validate Pi ID
        if pi_id not in RASPBERRY_PIS:
            return jsonify({
                'error': f'Invalid Pi ID: {pi_id}',
                'valid_pis': list(RASPBERRY_PIS.keys())
            }), 400
        
        # Get Pi info
        pi_config = RASPBERRY_PIS[pi_id]
        
        # Validate HAT and relay numbers
        num_hats = pi_config.get('num_relay_hats', 3)
        if hat < 0 or hat >= num_hats:
            return jsonify({'error': f'Invalid HAT number. Must be 0-{num_hats-1}'}), 400
        
        if relay < 1 or relay > 8:
            return jsonify({'error': 'Invalid relay number. Must be 1-8'}), 400
        
        # Get state from request
        data = request.get_json()
        if data is None or 'state' not in data:
            return jsonify({'error': 'Missing state in request body'}), 400
        
        state = data['state']
        if state not in [0, 1]:
            return jsonify({'error': 'State must be 0 or 1'}), 400
        
        # Send direct relay control to Pi (relay is already 1-based, no conversion!)
        pi_data = {
            'pi_id': pi_id,
            'switch_name': f'{pi_id}_HAT{hat}_R{relay}',  # Descriptive name
            'hat': hat,
            'relay': relay,
            'state': state
        }
        
        response, status_code = forward_to_pi(
            pi_id,
            f'/api/relay/control',
            method='POST',
            data=pi_data
        )
        
        return jsonify(response), status_code
    
    @app.route('/api/relay/<pi_id>/<int:hat>/<int:relay>', methods=['GET'])
    def get_relay_state_by_number(pi_id, hat, relay):
        """
        Get the state of a relay by Pi ID, HAT number, and relay number.
        
        Args:
            pi_id: Pi identifier (e.g., 'pi_1', 'pi_2')
            hat: HAT number (0-based)
            relay: Relay number (1-based, 1-8)
        
        Example:
            GET /api/relay/pi_1/0/1
            -> Gets state of Pi 1, HAT 0, Relay 1
        """
        # Validate Pi ID
        if pi_id not in RASPBERRY_PIS:
            return jsonify({
                'error': f'Invalid Pi ID: {pi_id}',
                'valid_pis': list(RASPBERRY_PIS.keys())
            }), 400
        
        # Get Pi info
        pi_config = RASPBERRY_PIS[pi_id]
        
        # Validate HAT and relay numbers
        num_hats = pi_config.get('num_relay_hats', 3)
        if hat < 0 or hat >= num_hats:
            return jsonify({'error': f'Invalid HAT number. Must be 0-{num_hats-1}'}), 400
        
        if relay < 1 or relay > 8:
            return jsonify({'error': 'Invalid relay number. Must be 1-8'}), 400
        
        # Forward to Pi (relay is already 1-based, no conversion needed!)
        response, status_code = forward_to_pi(
            pi_id,
            f'/api/relay/{hat}/{relay}',
            method='GET'
        )
        
        return jsonify(response), status_code
    
    # ========== Switch List and Chassis Endpoints ==========
    
    @app.route('/api/switch/list', methods=['GET'])
    def list_all_switches():
        """Get a list of all valid switch names and their current states from all Pis"""
        all_switches = {}
        errors = []
        
        # Query each Pi once for all its switches
        for pi_id in RASPBERRY_PIS:
            response, status_code = forward_to_pi(
                pi_id,
                '/api/switch/list',
                method='GET'
            )
            
            if status_code == 200 and isinstance(response, dict):
                # Extract switches from Pi response (response format: {"switches": {...}})
                pi_switches = response.get('switches', {})
                all_switches.update(pi_switches)
            else:
                errors.append({
                    'pi_id': pi_id,
                    'error': response.get('error', 'Unknown error')
                })
        
        # switch_info covers every configured switch, so the page can show
        # switches on an unreachable Pi as unknown instead of hiding them
        result = {'switches': all_switches, 'switch_info': router.switch_info}
        if errors:
            result['errors'] = errors
        
        return jsonify(result)
    
    @app.route('/api/switch/chassis/<int:chassis_num>', methods=['GET'])
    def get_chassis_switches(chassis_num):
        """Get all switches for a specific chassis"""
        if chassis_num < 1 or chassis_num > 4:
            return jsonify({'error': 'Chassis number must be 1-4'}), 400
        
        pi_id = router.get_pi_for_chassis(chassis_num)
        
        if pi_id is None:
            return jsonify({
                'error': f'No Pi configured to control chassis {chassis_num}',
                'available_chassis': sorted(router.chassis_to_pi.keys())
            }), 404
        
        response, status_code = forward_to_pi(
            pi_id,
            f'/api/switch/chassis/{chassis_num}',
            method='GET'
        )
        
        return jsonify(response), status_code
    
    # ========== Direct Relay Control (if needed for debugging) ==========
    
    @app.route('/api/pis', methods=['GET'])
    def list_pis():
        """List all configured Raspberry Pis and their status"""
        pi_list = []
        
        with pi_status_lock:
            pi_statuses = dict(pi_status_cache)
        
        for pi_id, pi_data in RASPBERRY_PIS.items():
            status = pi_statuses.get(pi_id, {'status': 'unknown'})
            
            pi_list.append({
                'pi_id': pi_id,
                'ip_address': pi_ips[pi_id],
                'mac_address': pi_data.get('mac_address'),
                'port': pi_data.get('port', 5001),
                'chassis': pi_data.get('chassis', []),
                'status': status.get('status'),
                'last_check': status.get('last_check'),
                'pi_url': get_pi_url(pi_id)
            })
        
        return jsonify({
            'raspberry_pis': pi_list,
            'total': len(pi_list)
        })
    
    @app.route('/api/status/history', methods=['GET'])
    def status_history():
        """Get status check history from the database"""
        pi_id_filter = request.args.get('pi_id')
        limit = request.args.get('limit', 100)
        
        try:
            limit = int(limit)
        except ValueError:
            limit = 100
        
        db_path = Path(__file__).parent.parent / 'status_history.db'
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row  # Return rows as dicts
        cursor = conn.cursor()
        
        if pi_id_filter:
            cursor.execute('''
                SELECT * FROM status_checks 
                WHERE pi_id = ? 
                ORDER BY timestamp DESC 
                LIMIT ?
            ''', (pi_id_filter, limit))
        else:
            cursor.execute('''
                SELECT * FROM status_checks 
                ORDER BY timestamp DESC 
                LIMIT ?
            ''', (limit,))
        
        rows = cursor.fetchall()
        conn.close()
        
        # Convert rows to list of dicts
        history = []
        for row in rows:
            history.append({
                'id': row['id'],
                'timestamp': row['timestamp'],
                'datetime': row['datetime'],
                'pi_id': row['pi_id'],
                'status': row['status'],
                'chassis_list': row['chassis_list'],
                'error_msg': row['error_msg'],
                'response_time_ms': row['response_time_ms'],
                'pi_response': row['pi_response']
            })
        
        return jsonify({
            'history': history,
            'count': len(history)
        })
    
    @app.route('/api/status/stats', methods=['GET'])
    def status_stats():
        """Get status statistics for all Pis"""
        pi_id_filter = request.args.get('pi_id')
        
        db_path = Path(__file__).parent.parent / 'status_history.db'
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        if pi_id_filter:
            cursor.execute('''
                SELECT 
                    pi_id,
                    status,
                    COUNT(*) as count,
                    AVG(response_time_ms) as avg_response_time
                FROM status_checks
                WHERE pi_id = ?
                GROUP BY pi_id, status
            ''', (pi_id_filter,))
        else:
            cursor.execute('''
                SELECT 
                    pi_id,
                    status,
                    COUNT(*) as count,
                    AVG(response_time_ms) as avg_response_time
                FROM status_checks
                GROUP BY pi_id, status
            ''')
        
        rows = cursor.fetchall()
        conn.close()
        
        stats = {}
        for row in rows:
            pi_id = row['pi_id']
            if pi_id not in stats:
                stats[pi_id] = {}
            stats[pi_id][row['status']] = {
                'count': row['count'],
                'avg_response_time_ms': round(row['avg_response_time'], 2) if row['avg_response_time'] else None
            }
        
        return jsonify({'stats': stats})

    return app

