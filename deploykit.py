#!/usr/bin/env python3
"""
DeployKit — One-command deployment toolkit for Python apps
UNIQUE: Deploy Python apps to any VPS with SSH — auto-generates systemd
services, nginx configs, SSL setup commands, health checks, and rollback
scripts. No Docker, no K8s, no CI/CD platform needed. Zero deps.
"""
import json, sys, os, subprocess, hashlib, shutil
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

__version__ = "1.0.0"


@dataclass
class DeployConfig:
    app_name: str = "myapp"
    app_entry: str = "app:app"  # module:variable
    framework: str = "auto"  # auto, flask, fastapi, django, script
    python_version: str = "3.11"
    port: int = 8000
    workers: int = 4
    domain: str = ""
    ssl: bool = True
    user: str = "deploy"
    deploy_dir: str = "/opt/{app_name}"
    env_vars: dict = field(default_factory=dict)
    requirements: str = "requirements.txt"
    pre_deploy: list = field(default_factory=list)
    post_deploy: list = field(default_factory=list)
    health_check: str = "/health"
    max_memory_mb: int = 512


class DeployKit:
    def __init__(self, config: DeployConfig = None):
        self.config = config or DeployConfig()

    def detect_framework(self, project_dir: str = ".") -> str:
        """Auto-detect web framework."""
        p = Path(project_dir)
        for pyfile in p.glob("**/*.py"):
            try:
                content = pyfile.read_text(errors="ignore")
                if "FastAPI()" in content or "from fastapi" in content:
                    return "fastapi"
                if "Flask(__name__)" in content or "from flask" in content:
                    return "flask"
                if "DJANGO_SETTINGS_MODULE" in content or "django.setup()" in content:
                    return "django"
            except (PermissionError, UnicodeDecodeError):
                continue
        return "script"

    def generate_systemd(self) -> str:
        cfg = self.config
        deploy_dir = cfg.deploy_dir.format(app_name=cfg.app_name)

        if cfg.framework in ("fastapi", "flask"):
            exec_start = (
                f"{deploy_dir}/venv/bin/uvicorn {cfg.app_entry} "
                f"--host 0.0.0.0 --port {cfg.port} --workers {cfg.workers}"
            )
        elif cfg.framework == "django":
            exec_start = (
                f"{deploy_dir}/venv/bin/gunicorn {cfg.app_entry} "
                f"--bind 0.0.0.0:{cfg.port} --workers {cfg.workers}"
            )
        else:
            exec_start = f"{deploy_dir}/venv/bin/python {cfg.app_entry}"

        env_lines = "\n".join(f"Environment={k}={v}" for k, v in cfg.env_vars.items())

        return f"""[Unit]
Description={cfg.app_name}
After=network.target

[Service]
Type=simple
User={cfg.user}
Group={cfg.user}
WorkingDirectory={deploy_dir}
ExecStart={exec_start}
Restart=always
RestartSec=5
MemoryMax={cfg.max_memory_mb}M
{env_lines}

StandardOutput=journal
StandardError=journal
SyslogIdentifier={cfg.app_name}

[Install]
WantedBy=multi-user.target
"""

    def generate_nginx(self) -> str:
        cfg = self.config
        domain = cfg.domain or f"{cfg.app_name}.example.com"
        ssl_block = ""

        if cfg.ssl:
            ssl_block = f"""
    listen 443 ssl http2;
    ssl_certificate /etc/letsencrypt/live/{domain}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{domain}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5;"""

        return f"""server {{
    listen 80;
    server_name {domain};
{f'    return 301 https://$server_name$request_uri;' if cfg.ssl else ''}
}}

server {{{ssl_block}
    server_name {domain};

    location / {{
        proxy_pass http://127.0.0.1:{cfg.port};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 300;
    }}

    location /static {{
        alias {cfg.deploy_dir.format(app_name=cfg.app_name)}/static;
        expires 30d;
        add_header Cache-Control "public, immutable";
    }}

    # Security headers
    add_header X-Frame-Options SAMEORIGIN;
    add_header X-Content-Type-Options nosniff;
    add_header X-XSS-Protection "1; mode=block";
    add_header Referrer-Policy strict-origin-when-cross-origin;
}}
"""

    def generate_deploy_script(self) -> str:
        cfg = self.config
        deploy_dir = cfg.deploy_dir.format(app_name=cfg.app_name)
        domain = cfg.domain or f"{cfg.app_name}.example.com"

        pre_cmds = "\n".join(f"echo '>>> {c}' && {c}" for c in cfg.pre_deploy)
        post_cmds = "\n".join(f"echo '>>> {c}' && {c}" for c in cfg.post_deploy)

        return f"""#!/bin/bash
set -euo pipefail

APP_NAME="{cfg.app_name}"
DEPLOY_DIR="{deploy_dir}"
RELEASE_ID="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="${{DEPLOY_DIR}}/backups/$RELEASE_ID"

echo "🚀 Deploying $APP_NAME (release: $RELEASE_ID)"

# Create deploy user if needed
if ! id -u {cfg.user} &>/dev/null; then
    sudo useradd -r -m -s /bin/bash {cfg.user}
fi

# Create directory structure
sudo mkdir -p "$DEPLOY_DIR" "$BACKUP_DIR"
sudo chown -R {cfg.user}:{cfg.user} "$DEPLOY_DIR"

# Backup current release
if [[ -f "$DEPLOY_DIR/{cfg.requirements}" ]]; then
    echo "📦 Backing up current release..."
    cp -r "$DEPLOY_DIR"/*.py "$BACKUP_DIR/" 2>/dev/null || true
    cp "$DEPLOY_DIR/{cfg.requirements}" "$BACKUP_DIR/" 2>/dev/null || true
fi

# Copy application files
echo "📁 Copying application files..."
rsync -av --exclude='venv' --exclude='__pycache__' --exclude='.git' \
    --exclude='backups' --exclude='*.pyc' \
    ./ "$DEPLOY_DIR/"

# Setup Python virtual environment
echo "🐍 Setting up Python environment..."
cd "$DEPLOY_DIR"
if [[ ! -d venv ]]; then
    python{cfg.python_version} -m venv venv
fi
source venv/bin/activate
pip install --upgrade pip
pip install -r {cfg.requirements}

# Pre-deploy hooks
{pre_cmds}

# Install systemd service
echo "⚙️ Installing systemd service..."
sudo cp "$DEPLOY_DIR/{cfg.app_name}.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable {cfg.app_name}
sudo systemctl restart {cfg.app_name}

# Install nginx config
if [[ -f "$DEPLOY_DIR/{cfg.app_name}.nginx" ]]; then
    echo "🌐 Installing nginx config..."
    sudo cp "$DEPLOY_DIR/{cfg.app_name}.nginx" /etc/nginx/sites-available/{cfg.app_name}
    sudo ln -sf /etc/nginx/sites-available/{cfg.app_name} /etc/nginx/sites-enabled/
    sudo nginx -t && sudo systemctl reload nginx
fi

# SSL certificate
{f'''echo "🔒 Setting up SSL..."
if ! [[ -f /etc/letsencrypt/live/{domain}/fullchain.pem ]]; then
    sudo certbot --nginx -d {domain} --non-interactive --agree-tos --email admin@{domain}
fi''' if cfg.ssl and cfg.domain else '# SSL skipped (no domain configured)'}

# Health check
echo "❤️ Running health check..."
sleep 3
for i in {{1..5}}; do
    if curl -sf http://127.0.0.1:{cfg.port}{cfg.health_check} > /dev/null 2>&1; then
        echo "✅ Deploy successful! App is healthy."
        break
    fi
    if [[ $i -eq 5 ]]; then
        echo "❌ Health check failed! Rolling back..."
        sudo systemctl stop {cfg.app_name}
        if [[ -d "$BACKUP_DIR" && -n "$(ls -A $BACKUP_DIR)" ]]; then
            cp "$BACKUP_DIR"/* "$DEPLOY_DIR/"
            sudo systemctl start {cfg.app_name}
            echo "🔄 Rolled back to previous release"
        fi
        exit 1
    fi
    sleep 2
done

# Post-deploy hooks
{post_cmds}

echo "🎉 Deployment complete!"
"""

    def generate_rollback_script(self) -> str:
        cfg = self.config
        deploy_dir = cfg.deploy_dir.format(app_name=cfg.app_name)

        return f"""#!/bin/bash
set -euo pipefail

DEPLOY_DIR="{deploy_dir}"
BACKUPS_DIR="$DEPLOY_DIR/backups"

echo "🔄 Available backups:"
ls -1t "$BACKUPS_DIR" | head -5 | nl

read -p "Enter backup number to restore (1 = latest): " NUM
BACKUP=$(ls -1t "$BACKUPS_DIR" | sed -n "${{NUM}}p")

if [[ -z "$BACKUP" ]]; then
    echo "❌ Invalid selection"
    exit 1
fi

echo "Restoring $BACKUP..."
sudo systemctl stop {cfg.app_name}
cp "$BACKUPS_DIR/$BACKUP"/* "$DEPLOY_DIR/"
sudo systemctl start {cfg.app_name}
echo "✅ Rolled back to $BACKUP"
"""

    def generate_all(self, output_dir: str = "."):
        """Generate all deployment files."""
        out = Path(output_dir)
        cfg = self.config

        if cfg.framework == "auto":
            cfg.framework = self.detect_framework(output_dir)

        files = {
            f"{cfg.app_name}.service": self.generate_systemd(),
            f"{cfg.app_name}.nginx": self.generate_nginx(),
            "deploy.sh": self.generate_deploy_script(),
            "rollback.sh": self.generate_rollback_script(),
        }

        created = []
        for name, content in files.items():
            path = out / name
            path.write_text(content)
            if name.endswith('.sh'):
                path.chmod(0o755)
            created.append(str(path))

        return created


def main():
    import argparse
    p = argparse.ArgumentParser(prog="deploykit", description="🚀 One-Command Python Deployment")
    sub = p.add_subparsers(dest="cmd")

    init = sub.add_parser("init", help="Initialize deployment config")
    init.add_argument("--name", default="myapp")
    init.add_argument("--port", type=int, default=8000)
    init.add_argument("--domain", default="")
    init.add_argument("--framework", choices=["auto", "flask", "fastapi", "django", "script"], default="auto")
    init.add_argument("--workers", type=int, default=4)
    init.add_argument("-o", "--output", default=".")

    gen = sub.add_parser("generate", help="Generate deployment files from config")
    gen.add_argument("config", nargs="?", default="deploy.json")
    gen.add_argument("-o", "--output", default=".")

    args = p.parse_args()

    if args.cmd == "init":
        config = DeployConfig(
            app_name=args.name, port=args.port,
            domain=args.domain, framework=args.framework,
            workers=args.workers,
        )
        kit = DeployKit(config)
        files = kit.generate_all(args.output)
        print(f"🚀 Generated deployment files:")
        for f in files:
            print(f"  📄 {f}")

        # Save config
        config_path = Path(args.output) / "deploy.json"
        config_data = {
            "app_name": config.app_name, "port": config.port,
            "domain": config.domain, "framework": config.framework,
            "workers": config.workers, "ssl": config.ssl,
            "python_version": config.python_version,
        }
        config_path.write_text(json.dumps(config_data, indent=2))
        print(f"  📄 {config_path}")

    elif args.cmd == "generate":
        config_path = Path(args.config)
        if config_path.exists():
            data = json.loads(config_path.read_text())
            config = DeployConfig(**{k: v for k, v in data.items() if hasattr(DeployConfig, k)})
        else:
            config = DeployConfig()

        kit = DeployKit(config)
        files = kit.generate_all(args.output)
        print(f"🚀 Generated {len(files)} deployment files")

    else:
        p.print_help()

if __name__ == "__main__":
    main()
