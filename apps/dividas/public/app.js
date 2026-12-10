"use strict";

const el = id => document.getElementById(id);
const formatter = new Intl.NumberFormat("pt-BR", {style: "currency", currency: "BRL"});
const money = cents => formatter.format(cents / 100);
const labels = {pagamento: "Pagamento", divida: "Dívida", base: "Base"};
const createLabels = {pagamento: "Registrar pagamento", divida: "Cadastrar dívida", base: "Registrar base"};
const systemTheme = matchMedia("(prefers-color-scheme: dark)");
let state;
let kind = "pagamento";
let editing = null;
let draftId;
let revision;
let busy = false;

function cents(text) {
  const value = text.trim();
  if (!/^(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d{1,2})?$/.test(value)) return null;
  const [whole, fraction = ""] = value.replaceAll(".", "").split(",");
  const number = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  return Number.isSafeInteger(number) && number > 0 && number <= 99999999999 ? number : null;
}

function today() {
  const now = new Date();
  return [now.getFullYear(), String(now.getMonth() + 1).padStart(2, "0"),
    String(now.getDate()).padStart(2, "0")].join("-");
}

function applyTheme() {
  const preference = el("theme").value;
  const dark = preference === "dark" || (preference === "system" && systemTheme.matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  document.querySelector('meta[name="theme-color"]').content = dark ? "#15221c" : "#fbfcf8";
}

try {
  const savedTheme = localStorage.getItem("dividas-theme");
  if (savedTheme === "light" || savedTheme === "dark") el("theme").value = savedTheme;
} catch {
  // O tema ainda pode ser trocado se o navegador bloquear o armazenamento.
}
el("theme").addEventListener("change", () => {
  applyTheme();
  try {
    localStorage.setItem("dividas-theme", el("theme").value);
  } catch {
    // A escolha vale enquanto a página estiver aberta.
  }
});
systemTheme.addEventListener("change", applyTheme);
applyTheme();

function newId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function message(text, error = false) {
  el("status").textContent = text;
  el("status").classList.toggle("error", error);
}

function renderLinks(selected) {
  el("link").replaceChildren(new Option("Sem vínculo", ""));
  for (const debt of state.lancamentos.filter(x => x.tipo === "divida")) {
    el("link").add(new Option(debt.nome, debt.id));
  }
  el("link").value = selected || "";
}

function editor(type, item = null) {
  if (busy) return;
  kind = type;
  editing = item;
  revision = state.revisao;
  draftId = item?.id || newId();
  el("editor").reset();
  el("name-box").hidden = type === "pagamento";
  el("name-label").textContent = type === "base" ? "Descrição / referência (opcional)" : "Descrição da dívida";
  el("name").required = type === "divida";
  el("name").value = item?.nome || "";
  el("date").value = item ? (item.data ?? "") : today();
  el("note").value = item?.observacao || "";
  el("amount").value = item ? (item.centavos / 100).toFixed(2).replace(".", ",") : "";
  el("amount-label").textContent = {pagamento: "Valor pago (R$)", divida: "Valor original (R$)", base: "Base bruta (R$)"}[type];
  el("link-box").hidden = type !== "base";
  renderLinks(item?.vinculo);
  el("amount").setCustomValidity("");
  el("form-title").textContent = item ? "Corrigir " + labels[type].toLowerCase() : createLabels[type];
  el("save").textContent = item ? "Salvar correção" : createLabels[type];
  el("cancel").hidden = !item;
  for (const btn of el("choices").querySelectorAll("button")) {
    btn.setAttribute("aria-pressed", String(btn.dataset.kind === kind));
  }
  renderDeduction();
}

function renderDeduction() {
  el("deduction").hidden = kind !== "base";
  if (kind !== "base") return;
  const amount = cents(el("amount").value);
  el("deduction").textContent = amount === null
    ? "Informe o valor bruto. O painel abate 80%."
    : "Abatimento de 80% · " + money(Math.floor((amount * 8 + 5) / 10));
}

function renderSimulation() {
  const result = el("simulation");
  if (!state) return;
  const balance = state.totais.saldo;
  const amount = cents(el("installment").value);
  if (!balance) { result.textContent = "Saldo quitado."; return; }
  if (!amount) { result.textContent = "Informe a parcela mensal em reais para calcular o prazo."; return; }
  const months = Math.ceil(balance / amount);
  result.textContent = "Prazo de " + months.toLocaleString("pt-BR") + (months === 1 ? " mês" : " meses") +
    " · Última parcela de " + money(balance - (months - 1) * amount) + ".";
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function renderList() {
  const list = el("list");
  list.replaceChildren();
  const debts = new Map(state.lancamentos.filter(x => x.tipo === "divida").map(x => [x.id, x.nome]));
  const filtered = state.lancamentos.filter(x => !el("filter").value || x.tipo === el("filter").value);
  for (const item of filtered.reverse()) {
    const row = element("li", undefined, "record");
    const info = element("div");
    const title = item.nome || labels[item.tipo];
    info.append(element("strong", title));
    const dateLabel = item.data ? item.data.split("-").reverse().join("/") : "Sem data";
    info.append(element("small", (item.nome ? labels[item.tipo] + " · " : "") + dateLabel));
    if (item.tipo === "base") {
      info.append(element("small", (debts.get(item.vinculo) || "Sem vínculo") + " · Abate " +
        money(Math.floor((item.centavos * 8 + 5) / 10))));
    }
    if (item.observacao) info.append(element("p", item.observacao));
    const right = element("div", undefined, "right");
    const edit = element("button", "Corrigir", "edit");
    edit.type = "button";
    edit.setAttribute("aria-label", "Corrigir " + title);
    edit.addEventListener("click", () => {
      if (busy) return;
      message(""); editor(item.tipo, item);
      el("form-title").scrollIntoView({block: "start"});
      el("amount").focus({preventScroll: true});
    });
    right.append(element("b", money(item.centavos)), edit);
    row.append(info, right); list.append(row);
  }
  if (!filtered.length) list.append(element("li", "Nenhum lançamento.", "empty"));
}

function render() {
  for (const key of ["saldo", "divida", "pagamento", "abatimentos"]) el(key).textContent = money(state.totais[key]);
  el("credit").hidden = !state.totais.credito;
  el("credit").textContent = "Crédito excedente · " + money(state.totais.credito);
  renderList(); renderSimulation();
}

async function load() {
  const response = await fetch("api/painel", {cache: "no-store"});
  if (!response.ok) throw new Error("Falha ao carregar. Verifique seu acesso privado e recarregue a página.");
  state = await response.json();
  render();
}

el("choices").addEventListener("click", event => {
  if (state && event.target.dataset.kind) { message(""); editor(event.target.dataset.kind); }
});
el("cancel").addEventListener("click", () => { message(""); editor("pagamento"); });
el("amount").addEventListener("input", () => { el("amount").setCustomValidity(""); renderDeduction(); });
el("installment").addEventListener("input", renderSimulation);
el("filter").addEventListener("change", () => { if (state) renderList(); });

el("editor").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy) return;
  const amount = cents(el("amount").value);
  if (!amount) {
    el("amount").setCustomValidity("Informe um valor positivo em reais, por exemplo 125,50.");
    el("amount").reportValidity(); return;
  }
  const item = {id: draftId, tipo: kind, centavos: amount, data: el("date").value || null,
    nome: kind === "pagamento" ? "" : el("name").value, observacao: el("note").value,
    vinculo: kind === "base" ? (el("link").value || null) : null};
  busy = true;
  el("fields").disabled = true;
  const correction = Boolean(editing);
  try {
    const response = await fetch("api/lancamentos", {method: "POST",
      headers: {"Content-Type": "application/json", "X-Painel": "1"},
      body: JSON.stringify({acao: correction ? "corrigir" : "criar", revisao: revision, lancamento: item})});
    const result = await response.json();
    if (response.status === 409) {
      await load();
      revision = state.revisao;
      if (correction) {
        busy = false;
        editor(kind, state.lancamentos.find(x => x.id === draftId));
        throw new Error("Os dados mudaram. A versão atual está no formulário. Confira e refaça a correção.");
      }
      renderLinks(item.vinculo);
    }
    if (!response.ok) throw new Error(result.erro || "Falha ao salvar.");
    state = result;
    busy = false;
    render(); editor("pagamento");
    message(correction ? "Correção salva. Saldo atualizado." : "Lançamento salvo. Saldo atualizado.");
  } catch (err) {
    message(err instanceof TypeError ? "Conexão interrompida. Tente salvar novamente." : err.message, true);
  } finally {
    busy = false; el("fields").disabled = false;
  }
});

load().then(() => {
  editor("pagamento"); el("fields").disabled = false;
}).catch(err => message(err.message, true));
