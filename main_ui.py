import argparse
import os

from audiobook_generator.config.ui_config import UiConfig
from audiobook_generator.ui.web_ui import host_ui


def handle_args():
    parser = argparse.ArgumentParser(description="WebUI for Epub to Audiobook convertor")
    parser.add_argument("--host", default=os.environ.get("WEBUI_HOST", "0.0.0.0"),
                        help="Host address (default: env WEBUI_HOST or 0.0.0.0)")
    parser.add_argument("--port", default=int(os.environ.get("WEBUI_PORT", 7070)), type=int,
                        help="Port number (default: env WEBUI_PORT or 7070)")

    ui_args = parser.parse_args()
    return UiConfig(ui_args)

def main():
    config = handle_args()
    host_ui(config)

if __name__ == "__main__":
    main()


