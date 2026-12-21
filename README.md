Run this script before starting the game. Send one newline-terminated command
per connection: HOLD starts the Arduino's active output; RELEASE stops it.
The bridge also stops the Arduino output whenever the game disconnects.

Install pyserial with: py -m pip install pyserial
Run with: py Scripts/arduino_hold_bridge.py --port COM3

The Arduino sketch must read lines from Serial and interpret the configured
active/inactive commands (defaults: 1 and 0).
