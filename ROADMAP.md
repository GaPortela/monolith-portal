# Plano da edição comunitária

Este roteiro descreve as melhorias propostas para a edição comunitária. A proposta é oferecer um portal self-hosted que organiza aplicações locais e externas por configuração. Cada instalação mantém sua própria lista de aplicações, destinos e permissões.

## Catálogo configurável

O administrador cadastra cada cartão em um único arquivo declarativo. A edição comunitária deve fornecer um exemplo comentado, validação de configuração e mensagens que apontem o campo inválido. Nome, descrição, ícone, destino e recursos opcionais ficam no cadastro. Em condições normais, adicionar um cartão deve exigir apenas editar a configuração e recarregá-la.

| Modalidade | Comportamento esperado |
|---|---|
| Link | Abre a URL configurada no navegador. Serve para sites externos e aplicações locais acessíveis ao usuário. |
| Proxy | Publica uma rota do painel e encaminha para um destino HTTP local ou remoto que o servidor consiga alcançar. A compatibilidade com subcaminhos e login depende da aplicação. |
| Sob demanda | Usa uma rota do painel e aciona um controlador autorizado quando a aplicação estiver parada. O primeiro executor previsto é Docker Compose local, com serviços pré-cadastrados. |

O modo link é o ponto de partida para URLs externas. O modo proxy recebe destinos fixos cadastrados pelo administrador e autentica o acesso às rotas privadas. Navegadores e chamadas recebidas pelo painel só selecionam entradas por identificador. Cada integração de controle declara suas capacidades, como ligar ou desligar. Serviços essenciais podem desabilitar o desligamento tanto na interface quanto na API.

Exemplo conceitual para discutir o formato. Os campos ainda fazem parte da proposta.

```yaml
aplicacoes:
  - id: documentacao
    nome: Documentação
    modalidade: link
    url: https://docs.example.org/
  - id: painel
    nome: Painel interno
    modalidade: proxy
    rota: /painel/
    destino: http://painel:3000/
```

## Wake-on-LAN

Adicionar **Acordar dispositivo** como ação opcional do catálogo. O administrador cadastra um identificador, o MAC e o emissor autorizado para a rede do dispositivo. O botão envia o pacote mágico por esse emissor. Se o dispositivo estiver em outra rede, a instalação precisa de um emissor que alcance o segmento de destino, como um agente local autorizado. O primeiro piloto pode usar um emissor na mesma LAN.

A interface distingue **Pacote enviado**, **Aguardando resposta** e **Dispositivo acessível**. O último estado depende de uma verificação configurada, como o serviço HTTP do host voltar a responder. Se o prazo expirar, o cartão mostra que a disponibilidade ainda não foi confirmada. A ação deve autenticar o usuário, aceitar apenas dispositivos cadastrados e limitar a frequência de disparo. O teste cobre sucesso, expiração e tentativas repetidas.

## Preparação para o GitHub

1. Preparar um repositório próprio com código, configuração de exemplo e um guia rápido usando Docker Compose. O primeiro exemplo deve abrir um link externo e encaminhar para uma aplicação de demonstração.
2. Documentar como adicionar uma aplicação, validar a configuração, ativar o modo sob demanda e cadastrar um dispositivo Wake-on-LAN. Documentar separadamente os requisitos de rede e a forma de controlar serviços.
3. Testar uma instalação limpa em ARM64 e amd64 antes de declarar suporte. Incluir testes de configuração, autorização, redirecionamentos, partida concorrente e timeout de Wake-on-LAN.
4. Definir licença e conferir os direitos de redistribuição dos ícones e dependências. Usar destinos e dados fictícios nos exemplos, com configurações privadas e segredos fornecidos fora do repositório.
5. Revisar o conteúdo e os exemplos antes de cada publicação no GitHub.
