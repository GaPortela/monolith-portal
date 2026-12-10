const api = "/api/apps/dividas/";
const statusBox = document.querySelector("#status");
const openButton = document.querySelector("#abrir");
const stopButton = document.querySelector("#parar");
const notice = document.querySelector("#aviso");
const monitoringList = document.querySelector("#servicos-monitoramento");
const monitoringNotice = document.querySelector("#aviso-monitoramento");
const labels = {parado:"Parado", iniciando:"Iniciando…", saudavel:"Saudável",
  em_uso:"Em uso", parando:"Parando…", falha:"Falha"};
let wantsOpen = false;
let current = "";
let timer;
let epoch = 0;

function message(text) {
  notice.textContent = text;
  notice.hidden = !text;
}
function isReady() {
  return current === "saudavel" || current === "em_uso";
}
function render(data) {
  current = data.estado;
  statusBox.dataset.estado = current;
  statusBox.querySelector("span").textContent = labels[current] || "Indisponível";
  const busy = current === "iniciando" || current === "parando";
  openButton.disabled = busy;
  stopButton.disabled = busy || current === "parado";
  openButton.textContent = isReady() ? "Abrir" : "Ligar e abrir";
  message(data.mensagem || data.erro || "");
  if (wantsOpen && isReady()) {
    wantsOpen = false;
    window.location.assign("/dividas/");
  }
  if (["falha","parado","parando"].includes(current)) wantsOpen = false;
}
async function update(action = "status") {
  const turn = ++epoch;
  clearTimeout(timer);
  if (action !== "status") {
    openButton.disabled = stopButton.disabled = true;
    message(action === "start" ? "Aguardando prontidão…" : "Aguardando as requisições em curso…");
  }
  try {
    const catalog = action === "status" && current === "";
    const path = catalog ? "/api/apps" : api + action;
    const options = action === "status" ? {} : {method:"POST", headers:{"X-Portal":"1"}};
    const response = await fetch(path, {...options, cache:"no-store"});
    let data = await response.json();
    if (catalog && response.ok) {
      data = data.find(app => app.id === "dividas");
      if (!data) throw new Error("Dívidas está indisponível no catálogo.");
      if (turn === epoch) {
        document.querySelector("#nome").textContent = data.nome;
        document.querySelector("#descricao").textContent = data.descricao;
        stopButton.hidden = data.pode_desligar !== true;
      }
    }
    if ((!response.ok && response.status !== 409) || !labels[data.estado]) {
      throw new Error(data.erro || "Não foi possível consultar a aplicação.");
    }
    if (turn === epoch) render(data);
  } catch (error) {
    if (turn === epoch) {
      wantsOpen = false;
      render({estado:"falha", mensagem:error.message || "Controlador indisponível."});
    }
  } finally {
    if (turn === epoch) {
      const busy = current === "iniciando" || current === "parando";
      timer = setTimeout(() => update(), busy ? 700 : 10000);
    }
  }
}
openButton.addEventListener("click", () => {
  if (isReady()) return window.location.assign("/dividas/");
  wantsOpen = true;
  update("start");
});
stopButton.addEventListener("click", () => {
  wantsOpen = false;
  update("stop");
});

function monitoringCard(app) {
  const card = document.createElement("article");
  card.className = "app-card";
  const cardHeading = document.createElement("div");
  cardHeading.className = "card-heading";
  const logoBox = document.createElement("div");
  logoBox.className = "app-logo";
  const logo = document.createElement("img");
  logo.src = "/logos/" + encodeURIComponent(app.id) + ".png";
  logo.width = logo.height = 36;
  logo.alt = "";
  logoBox.append(logo);
  const info = document.createElement("div");
  const heading = document.createElement("h3");
  heading.textContent = app.nome;
  const description = document.createElement("p");
  description.textContent = app.descricao;
  info.append(heading, description);
  cardHeading.append(logoBox, info);
  const status = document.createElement("div");
  status.className = "app-status";
  status.dataset.estado = app.estado;
  const dot = document.createElement("i");
  dot.setAttribute("aria-hidden", "true");
  status.append(dot, app.estado === "saudavel" ? "Saudável" : "Sem resposta");
  const actions = document.createElement("div");
  actions.className = "actions";
  const link = document.createElement("a");
  link.className = "app-link";
  link.href = app.url;
  link.textContent = "Abrir";
  link.setAttribute("aria-label", "Abrir " + app.nome);
  actions.append(link);
  if (!app.pode_desligar) {
    const policy = document.createElement("span");
    policy.className = "policy";
    policy.textContent = "Sempre ligado";
    actions.append(policy);
  }
  card.append(cardHeading, status, actions);
  return card;
}

async function loadMonitoring() {
  try {
    const response = await fetch("/api/monitoramento", {cache:"no-store"});
    if (!response.ok) throw new Error();
    monitoringList.replaceChildren(...(await response.json()).map(monitoringCard));
    monitoringNotice.textContent = "";
  } catch {
    monitoringNotice.textContent = "Não foi possível consultar o monitoramento.";
  }
}
update();
loadMonitoring();
