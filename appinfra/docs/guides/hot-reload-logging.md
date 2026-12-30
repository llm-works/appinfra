---
title: Hot-Reload Logging Configuration
keywords:
  - hot reload
  - live reload
  - dynamic config
  - runtime logging
  - watchdog
  - file watcher
  - log level
  - reload config
aliases:
  - live-logging
  - dynamic-logging
---

# Hot-Reload Logging Configuration

Automatically reload logging configuration when config files change, without restarting your
application. Useful for adjusting log levels and display options in long-running services.

## Installation

Hot-reload requires the optional `watchdog` dependency:

```bash
pip install appinfra[hotreload]
```

## Quick Start

### Via AppBuilder

```python
from appinfra.app.builder import AppBuilder

app = (
    AppBuilder("my-service")
    .config.with_spec(
        "myorg", "my-service"
    )  # etc/my-service.yaml beside the module or script
    .with_hot_reload(True)  # Watch the resolved config file
    .done()
    .logging.with_level("info")
    .done()
    .build()
)
```

### Via Configuration File

```yaml
# etc/my-service.yaml
logging:
  level: info
  location: 1
  colors: true
  location_color: gray-15

  hot_reload:
    enabled: true
    debounce_ms: 500  # Wait 500ms after file change before reloading
```

## Configuration Options

### YAML Configuration

```yaml
logging:
  # Standard logging options (can be hot-reloaded)
  level: debug           # Log level: trace2, trace, debug, info, warning, error, critical
  location: 2            # File location depth (0=none, 1=file:line, 2=full path)
  micros: true           # Microsecond timestamp precision
  colors: true           # Enable colored output
  location_color: cyan   # Color for file location (e.g., gray-15, cyan, magenta)

  # Topic-based log levels (can be hot-reloaded)
  topics:
    /db.*: debug         # Database logs at debug level
    /api.*: info         # API logs at info level
    /auth.*: warning     # Auth logs at warning level

  # Hot-reload settings
  hot_reload:
    enabled: true
    debounce_ms: 500     # Debounce rapid file changes (default: 500ms)
```

### Programmatic Configuration

```python
app = (
    AppBuilder("my-service")
    .config.with_spec("myorg", "my-service")  # A config source must be declared first
    .with_hot_reload(True, debounce_ms=1000)
    .done()
    .build()
)
```

## What Can Be Hot-Reloaded

| Setting | Hot-Reloadable | Notes |
|---------|----------------|-------|
| `level` | Yes | Global log level |
| `location` | Yes | File location depth |
| `micros` | Yes | Timestamp precision |
| `colors` | Yes | Color output toggle |
| `location_color` | Yes | Location text color |
| `topics` | Yes | Topic-based log levels |
| Custom sections | Yes | Via section callbacks |
| File handlers | No | Requires restart |
| Handler paths | No | Requires restart |

A handler with a `level` of its own keeps it: with `level: error` it gets errors only, whatever the
global `level` becomes. A handler that is to follow the global `level` is configured without one.

## How It Works

1. **File Watcher**: Uses `watchdog` to monitor config files for changes
2. **Include Tracking**: Automatically watches all included files (via `!include` tags)
3. **Debouncing**: Waits for `debounce_ms` after last change to avoid rapid reloads
4. **Holder Update**: Updates root logger's holder (shared with all child loggers)
5. **Thread-Safe**: All updates are thread-safe using locks

### Watching Included Files

If your logging configuration uses `!include` to split configs across files, **all included files
are automatically watched**. Modifying any file in the include chain triggers a reload:

```yaml
# etc/config.yaml (watched)
logging: !include "./logging.yaml"

# etc/logging.yaml (also watched!)
level: info
handlers: !include "./handlers.yaml"

# etc/handlers.yaml (also watched!)
console:
  type: console
  enabled: true
```

Editing `handlers.yaml` will trigger a hot-reload, even though it's nested two levels deep.

### Architecture

```
Config File Change
       ↓
   ConfigWatcher (watchdog)
       ↓ (debounced)
   ┌──────────────────────────────────────┐
   │  on_change callback invoked          │
   │  (ConfigReloader updates logger)  │
   ├──────────────────────────────────────┤
   │  Root Logger's Holder updated        │  ← Logging updates
   │  All child loggers share holder      │
   │  Formatters read new config          │
   ├──────────────────────────────────────┤
   │  Section callbacks notified          │  ← Custom section updates
   │  (proxy.plugins, cache, etc.)        │
   └──────────────────────────────────────┘
```

The `ConfigWatcher` is generic - it watches files and calls the `on_change` callback with the full
config dict. The `ConfigReloader` class (in `appinfra.log`) handles the logger-specific updates.

### Accessing from Tools

Tools can access the watcher via `self.app.config_watcher`:

```python
class MyTool(Tool):
    def setup(self):
        watcher = self.app.config_watcher
        if watcher:
            watcher.add_section_callback("my_tool.options", self._on_options_changed)

    def _on_options_changed(self, options):
        self.timeout = options.get("timeout", 30)
```

## Manual Reload

Force an immediate config reload without waiting for file changes:

```python
# Access watcher via app instance
watcher = app.config_watcher
if watcher:
    watcher.reload_now()
```

## Section Callbacks

Register callbacks for arbitrary config sections (not just logging):

```python
def on_plugins_changed(plugins_config):
    """Called when proxy.plugins section changes."""
    print(f"Plugins updated: {plugins_config}")


def on_cache_changed(cache_config):
    """Called when cache section changes."""
    print(f"Cache TTL: {cache_config.ttl}")


watcher = app.config_watcher
if watcher:
    watcher.add_section_callback("proxy.plugins", on_plugins_changed)
    watcher.add_section_callback("cache", on_cache_changed)
```

Section callbacks receive the section's value as a `DotDict` after each config reload. Use
dot-notation paths for nested sections (e.g., `"proxy.plugins.auth"`).

To unregister:

```python
watcher.remove_section_callback("proxy.plugins", on_plugins_changed)
```

## Hot-Reload in Child Processes

The watcher runs in the application's process and reloads that process's loggers. A runtime
process task (`spawn(..., target=Target.ISOLATED)`) or Scheduler worker logs through the
runtime's logger, which crosses to the child as it starts:

- formatting follows a reload: the child's records are formatted by the parent's handlers
- the level of the runtime's logger follows a reload too, and applies to the child's records:
  raising it filters a running child's records as well
- the child's own level and topic rules are the ones it started with: a record below its
  starting level, the lowest level the runtime's logger let through when the child started, is
  dropped in the child, so lowering the level, or a topic rule, reaches only the children
  started after the reload

### Using Ticker for Periodic Tasks

The `Ticker` class supports three usage patterns:

```python
# 1. Callback-based (existing pattern)
ticker = Ticker(lg, lambda: do_work(), secs=5)
ticker.run()

# 2. Iterator (for-loop)
for tick in Ticker(lg, secs=5):
    do_work()

# 3. Iterator with context manager (recommended for signal handling)
with Ticker(lg, secs=5) as t:
    for tick in t:
        do_work()
        # Stops gracefully on SIGTERM/SIGINT
```

The context manager installs signal handlers that stop iteration on SIGTERM/SIGINT, and restores
the previous handlers on exit.

## Example: Dynamic Log Level Adjustment

```yaml
# etc/my-service.yaml - Initial state
logging:
  level: info
  hot_reload:
    enabled: true
```

```python
# my_service.py
from appinfra.app.builder import AppBuilder

app = (
    AppBuilder("my-service")
    .config.with_spec("myorg", "my-service")
    .with_hot_reload(True)
    .done()
    .build()
)

# Application runs with INFO level...

# Edit config.yaml while running:
# logging:
#   level: debug

# Logs automatically switch to DEBUG level without restart!
```

## Troubleshooting

### Hot-reload not working

1. **Check watchdog is installed**: `pip install appinfra[hotreload]`
2. **Verify config path**: Ensure the path is correct and file exists
3. **Check debounce**: Try reducing `debounce_ms` for faster response
4. **Check logs**: Look for "hot-reload watcher started" debug message

### Performance considerations

- File watching has minimal overhead (OS-level notifications)
- Debouncing prevents excessive reloads
- Config parsing only happens on actual changes
- Thread-safe updates don't block logging

## See Also

- [Logging System](../api/logging.md) - Full logging API reference
- [AppBuilder](../api/app-builder.md) - Application builder documentation
- [Config-Based Logging](config-based-logging.md) - YAML configuration basics

## API Reference

### App Helper Methods

```python
# Create ConfigWatcher for manual hot-reload setup
watcher = app.create_config_watcher()  # Returns None if not configured
if watcher:
    reloader = ConfigReloader(lg)
    watcher.configure("config.yaml", on_change=reloader)
    watcher.start()
```

### ConfigWatcher

```python
from appinfra.config import ConfigWatcher

# etc_dir passed to constructor, config_file (filename only) to configure()
watcher = ConfigWatcher(lg=logger, etc_dir="/etc/myapp")
watcher.configure(
    config_file="config.yaml",  # Filename only, relative to etc_dir
    debounce_ms=500,
    on_change=callback,  # Called with full config dict on change
)
watcher.start()
# ...
watcher.stop()
```

### ConfigReloader

```python
from appinfra.log import ConfigReloader

# Creates a callback that updates logger config
reloader = ConfigReloader(root_logger, section="logging")

# Use with ConfigWatcher
watcher.configure("config.yaml", on_change=reloader)
```
