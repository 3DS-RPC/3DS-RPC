# Created by Deltaion Lee (MCMi460) & Preloading on Github
# This is my private file, but with all of the dangerous stuff removed
# You can use it as a template for yours

###### NINTENDO INFO ##########

NINTENDO_SERIAL_NUMBER:str = "" # Serial number on console minus the last digit
NINTENDO_MAC_ADDRESS:str = "" # Console MAC address (see WiFi settings), all lowercase with no colons
NINTENDO_DEVICE_CERT:bytes = bytes.fromhex("") # Unique console certificate. Get from sniffing traffic or from LocalSeedFriendCode
NINTENDO_DEVICE_NAME:str = "" # Doesn't matter

# 3DS does NOT send NEX credentials over NASC
# They are generated once when the account is created and stored on the device
# Homebrew like https://github.com/Stary2001/nex-dissector/tree/master/get_3ds_pid_password
# can be used to dump the PID and password
# You must dump the nex keys for each network.

NINTENDO_PID:int = 0
NINTENDO_NEX_PASSWORD:str = ''

NINTENDO_PID_HMAC:str = "" # Sniff console traffic or dump from friends title save (bytes 66-84)

NINTENDO_REGION:int = 1 # USA
NINTENDO_LANGUAGE:int = 1 # English

##### PRETENDO INFO #######

PRETENDO_SERIAL_NUMBER:str = "" # Serial number on console minus the last digit
PRETENDO_MAC_ADDRESS:str = "" # Console MAC address (see WiFi settings), all lowercase with no colons
PRETENDO_DEVICE_CERT:bytes = bytes.fromhex("") # Unique console certificate. Get from sniffing traffic or from LocalSeedFriendCode
PRETENDO_DEVICE_NAME:str = "" # Doesn't matter

# 3DS does NOT send NEX credentials over NASC
# They are generated once when the account is created and stored on the device
# Homebrew like https://github.com/Stary2001/nex-dissector/tree/master/get_3ds_pid_password
# can be used to dump the PID and password
# You must dump the nex keys for each network.

PRETENDO_PID:int = 0
PRETENDO_NEX_PASSWORD:str = ''

PRETENDO_PID_HMAC:str = "" # Sniff console traffic or dump from friends title save (bytes 66-84)

PRETENDO_REGION:int = 1 # USA
PRETENDO_LANGUAGE:int = 1 # English

# Pretendo friend adds/removes per paced batch. 1 = one at a time;
# set e.g. 10 to send up to 10 operations in parallel per pacing window.
# Pretendo add/remove RPCs are slow; send five concurrently per batch. The
# pacer (FRIEND_OP_RATE) still controls aggregate operations per second.
PRETENDO_FRIEND_BATCH_SIZE:int = 5

### TIMING / COOLDOWNS (seconds unless noted) ###
# These are defaults shared by the web server and worker; matching environment
# variables can also override each one. Tune queue windows and cooldowns here
# instead of hunting through server.py, scheduler.py, and worker modules.
SCHEDULER_WINDOW: int = 100                          # total remote friend window
SCHEDULER_FAST_SLOTS: int = 90                       # slots reserved for fast/priority consoles
SCHEDULER_LOOP_DELAY: int = 2                        # seconds between worker loops
SCHEDULER_STARTUP_DELAY: int = 2                     # initial comment-update pause
SCHEDULER_FAST_INTERVAL: int = 2 * 60                # online/new/priority-checked consoles
SCHEDULER_SLOW_INTERVAL: int = 30 * 60               # recently active offline consoles
SCHEDULER_SLOW_DORMANT_INTERVAL: int = 3 * 60 * 60   # consoles quiet beyond warm window
SCHEDULER_NEW_WINDOW: int = 30 * 60                  # account age treated as "new"
SCHEDULER_ONLINE_WINDOW: int = 30 * 60               # last_online recency treated as online
SCHEDULER_WARM_WINDOW: int = 3 * 24 * 60 * 60        # activity cutoff before dormant tier
SCHEDULER_SLOW_STARVATION_LIMIT: int = 24 * 60 * 60  # overdue slow priority cutoff
PRESENCE_STALE_SECONDS: int = 10 * 60                # clear Discord status when presence is unconfirmed
REFRESH_COOLDOWN_SECONDS: int = 4 * 60 * 60          # manual Mii/profile refresh cooldown
PRIORITY_CHECK_COOLDOWN_SECONDS: int = 24 * 60 * 60  # manual dormant-console priority check cooldown
PRIORITY_CHECK_WINDOW_SECONDS: int = 12 * 60 * 60    # how long a priority check stays active while offline
PRIORITY_CHECK_SLOW_GRACE_SECONDS: int = 12 * 60 * 60  # slow-lane grace after the priority window times out
PROFILE_RETRY_COOLDOWN_SECONDS: int = 30 * 60        # retry delay after profile scrape failure
FRIEND_OP_RETRY_COOLDOWN: int = 10 * 60              # quarantine delay after friend op failure

#########################
# Now, Discord secrets! #
# Keep in mind that you #
# will need the scope:  #
# activities.write in   #
# order to replicate    #
# this step.            #
CLIENT_ID:int = 0 # Taken from OAuth2 page
CLIENT_SECRET:str = "" # Taken from OAuth2 page
DISCORD_SCOPE:str = "identify activities.write" # OAuth2 scope(s), space-separated if multiple
DISCORD_WEBHOOK_URL:str = ""

#### SERVER-SPECIFIC ####
# Finally, we're grabbing #
# server-specific things. #
# This mostly only        #
# pertains to the domain. #
# See format below  \/    #
HOST:str = ""
# http(s)://subdomain.domain.extension
# No ending slash!
# Leave empty to derive the OAuth redirect from the request.

# Shared secret for trusted read-only integrations (e.g. the Discord bot).
# It may look up any friend code without owning that console. Write
# endpoints still require the console owner's personal key.
# Generate one with:
#   python -c "import secrets; print(secrets.token_hex(32))"
# Leave empty to disable the bot key.
BOT_API_KEY:str = ""

### DATABASE-SPECIFIC ###
# The URL of the database to connect to.
#
# For example, with SQLite3, you would connect to the following:
#    sqlite:////home/xyz/my_database.db
# With MySQL, you would use the following:
#     mysql://DB_USERNAME:DB_PASSWORD@DB_HOST/DBNAME
# SQLAlchemy supports many other databases.
# Refer to https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls for format.
DB_URL:str = "sqlite:///./sqlite/fcLibrary.db"
