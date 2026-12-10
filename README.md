# Monolith Portal

Prévia técnica de um portal privado para organizar aplicações self-hosted. A interface mostra o estado dos serviços e permite iniciar e parar o aplicativo de demonstração Dívidas. O controlador local aguarda o teste de prontidão, e o portal abre a aplicação quando ela está disponível.

A prévia contém um aplicativo de demonstração, uma seção opcional de monitoramento com três portas predefinidas e testes com dados fictícios. O catálogo configurável, o Caddy como entrada única e o Wake-on-LAN estão no [roteiro](ROADMAP.md). A licença comunitária ainda está em definição.

## Preparar o piloto

O piloto foi desenvolvido em Linux ARM64 com Python 3.12+, systemd de usuário, Docker Compose e Tailscale. Use um ambiente de teste dedicado à prévia e um usuário com acesso ao Docker local. A identidade da sessão autorizada deve pertencer à sua tailnet.

Clone em `~/monolith-portal`, o caminho esperado pelas unidades de exemplo. Crie os diretórios privados e inicialize o arquivo de dados vazio.

```sh
install -d -m 0700 ~/.config/monolith ~/.local/share/monolith-portal/data ~/.local/share/monolith-portal/socket
install -m 0600 .env.example ~/.config/monolith/portal.env
if [ ! -e "$HOME/.local/share/monolith-portal/data/dados.json" ]; then
  PYTHONPATH=apps/dividas python3 -c 'import json, ledger; print(json.dumps(ledger.empty()))' \
    > ~/.local/share/monolith-portal/data/dados.json
fi
```

Edite `~/.config/monolith/portal.env`. Preencha o IPv4 exibido por `tailscale ip -4`, o login autorizado, os caminhos absolutos criados acima, seu UID e seu GID. Garanta que a porta 8766 esteja livre.

```sh
docker compose --env-file "$HOME/.config/monolith/portal.env" \
  -p monolith-dividas -f apps/dividas/compose.yml build dividas
docker compose --env-file "$HOME/.config/monolith/portal.env" \
  -p monolith-dividas -f apps/dividas/compose.yml create --no-build dividas
systemctl --user enable --now "$PWD/apps/portal/monolith-controlador.service"
systemctl --user enable --now "$PWD/apps/portal/monolith-portal.service"
```

Abra `http://<IP-TAILSCALE>:8766/` a partir de um dispositivo autorizado e selecione **Ligar e abrir**. O frontend confere a identidade Tailscale e se comunica com o controlador por um socket local. Mantenha a porta restrita à interface Tailscale.

Grafana, Prometheus e Node Exporter são opcionais. A prévia consulta respectivamente as portas 3000, 9090 e 9100 e informa quando estão indisponíveis.

## Rodar os testes

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s apps/portal
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s apps/dividas
```
