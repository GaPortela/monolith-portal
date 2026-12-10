"""Regras em centavos e persistência atômica do painel pessoal."""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from uuid import UUID

DEFAULT_DATA = Path('/var/lib/monolith-portal/dividas.json')
KINDS = ('divida', 'pagamento', 'base')
MAX_CENTS = 99_999_999_999
MAX_TOTAL = 9_007_199_254_740_991  # Inteiro exato no navegador.


class Conflict(ValueError):
    pass


def deduction(cents):
    return (cents * 8 + 5) // 10


def totals(entries):
    sums = dict.fromkeys(KINDS, 0)
    deductions = unlinked = 0
    for item in entries:
        amount = item['centavos']
        sums[item['tipo']] += amount
        if item['tipo'] == 'base':
            deductions += deduction(amount)
            if not item['vinculo']:
                unlinked += deduction(amount)
    net = sums['divida'] - sums['pagamento'] - deductions
    if max(sums.values()) + deductions + sums['pagamento'] > MAX_TOTAL:
        raise ValueError('Total acima do limite suportado.')
    return {**sums, 'abatimentos': deductions, 'semVinculo': unlinked,
            'saldo': max(net, 0), 'credito': max(-net, 0)}


def validate(item, entries):
    keys = {'id', 'tipo', 'centavos', 'data', 'nome', 'observacao', 'vinculo'}
    if not isinstance(item, dict) or set(item) != keys:
        raise ValueError('Campos do lançamento inválidos.')
    if not isinstance(item['id'], str) or str(UUID(item['id'])) != item['id']:
        raise ValueError('Identificador inválido.')
    kind = item['tipo']
    if kind not in KINDS:
        raise ValueError('Tipo inválido.')
    if type(item['centavos']) is not int or not 0 < item['centavos'] <= MAX_CENTS:
        raise ValueError('Informe um valor positivo com até duas casas decimais.')
    if item['data'] is not None:
        if not isinstance(item['data'], str) or date.fromisoformat(item['data']).isoformat() != item['data']:
            raise ValueError('Data inválida.')
    if any(not isinstance(item[k], str) or len(item[k]) > 4096 for k in ('nome', 'observacao')):
        raise ValueError('Descrição ou observação inválida.')
    if kind == 'divida' and not item['nome'].strip():
        raise ValueError('Informe a descrição da dívida.')
    if kind == 'divida' and any(e['tipo'] == kind and e['id'] != item['id'] and
                                e['nome'].strip().casefold() == item['nome'].strip().casefold()
                                for e in entries):
        raise ValueError('Já existe uma dívida com essa descrição.')
    if item['vinculo'] is not None:
        if kind != 'base' or not any(e['tipo'] == 'divida' and e['id'] == item['vinculo'] for e in entries):
            raise ValueError('Vínculo de dívida inválido.')


def empty():
    return {'versao': 1, 'revisao': 0, 'importacao': None, 'lancamentos': []}


def read(path):
    with path.open(encoding='utf-8') as stream:
        state = json.load(stream)
    if state.get('versao') != 1 or not isinstance(state.get('lancamentos'), list):
        raise ValueError('Formato de arquivo incompatível.')
    return state


@contextmanager
def transaction(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # O inode do diretório permanece estável durante os.replace do arquivo.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write(path, state):
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.gravacao-',
                                         encoding='utf-8', delete=False) as stream:
            name = stream.name
            json.dump(state, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if name:
            Path(name).unlink(missing_ok=True)


def save_item(path, item, revision, creating):
    with transaction(path):
        state = read(path)
        entries = state['lancamentos']
        validate(item, entries)
        idx = next((i for i, old in enumerate(entries) if old['id'] == item['id']), None)
        if idx is not None and entries[idx] == item:
            return state
        if type(revision) is not int or revision != state['revisao']:
            raise Conflict('Outro lançamento foi salvo. Confira os dados atualizados e tente novamente.')
        if creating:
            if idx is not None:
                raise Conflict('O identificador já existe.')
            entries.append(item)
        else:
            if idx is None or entries[idx]['tipo'] != item['tipo']:
                raise ValueError('Lançamento inválido para correção.')
            entries[idx] = item
        totals(entries)
        state['revisao'] += 1
        write(path, state)
        return state
