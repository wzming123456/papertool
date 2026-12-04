import argparse
import getpass
import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from waitress import serve

from .app import create_app
from .config import Settings
from .risk import Validation
from .store import Conflict


def server_options(settings):
    options = {"host": "127.0.0.1", "port": settings.port, "threads": 4}
    if settings.public_ip:
        options.update(trusted_proxy="127.0.0.1",
                       trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"})
    return options


def main():
    parser = argparse.ArgumentParser(description="Alpaca Paper Desk")
    parser.add_argument("action", nargs="?", choices=("serve", "create-user", "generate-secret"), default="serve")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args()
    if args.action == "generate-secret":
        print(secrets.token_urlsafe(40))
        return
    load_dotenv(args.env_file)
    try:
        settings = Settings.from_env(os.environ)
        app = create_app(settings, start_workers=args.action == "serve")
        if args.action == "create-user":
            username = input("Web 用户名：").strip()
            password = getpass.getpass("Web 密码（至少 12 位）：")
            if password != getpass.getpass("再输入一次密码："):
                raise Validation("两次密码不一致。")
            app.extensions["auth"].create_user(username, password)
            print("用户已创建。网页首次验证密码后会显示认证器绑定二维码。")
        else:
            print(f"Alpaca Paper Desk {settings.version} · http://127.0.0.1:{settings.port}", flush=True)
            serve(app, **server_options(settings))
    except (Validation, Conflict, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
