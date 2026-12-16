"""Parse the worklist expression language into fixed SQL and bound values."""

import re
from dataclasses import dataclass
from datetime import date

MAX_EXPRESSION_LENGTH = 4000
MAX_NESTING = 16

TOKEN = re.compile(
    r"(?P<string>'(?:[^']|'')*')|(?P<number>[+-]?[0-9]+)|"
    r"(?P<word>[a-zA-Z_][a-zA-Z_0-9]*)|(?P<symbol>!=|<>|<=|>=|[=<>\(\)])"
)
COMPARISONS = {'=': '=', '!=': '<>', '<>': '<>', '<': '<', '>': '>', '<=': '<=', '>=': '>='}


@dataclass(frozen=True)
class Field:
    sql: str
    kind: str = 'text'
    lookup: bool = False


FIELDS = {
    'studydescription': Field("COALESCE(NULLIF(st.description, ''), NULLIF(ps.study_desc, ''))"),
    'facilityname': Field("COALESCE(NULLIF(fac.name, ''), NULLIF(loc.name, ''))"),
    'stationname': Field(
        "SELECT s.station_name AS value FROM public.series s "
        "WHERE s.study_fk = ps.pk AND NULLIF(BTRIM(s.station_name), '') IS NOT NULL",
        lookup=True,
    ),
    'accessionnumber': Field("NULLIF(e.localacc, '')"),
    'patientid': Field("NULLIF(dp.patientid, '')"),
    'patientname': Field("NULLIF(CONCAT_WS(', ', NULLIF(TRIM(dp.surname), ''), NULLIF(TRIM(dp.name), '')), '')"),
    'modality': Field("COALESCE(NULLIF(mod.externalcode, ''), NULLIF(mod.description, ''))"),
    'bodypart': Field("NULLIF(bp.description, '')"),
    'studygroup': Field("NULLIF(sg.description, '')"),
    'studydate': Field("CASE WHEN ps.study_date ~ '^[0-9]{8}$' THEN ps.study_date END", 'dicom_date'),
    'admissiondate': Field('e.createdon::date', 'date'),
    'instances': Field('nextris.available_image_count_for_exam(e.guid)', 'number'),
}


class ExpressionError(ValueError):
    def __init__(self, message, position):
        super().__init__(message)
        self.position = position


def compile_worklist_expression(expression):
    if not isinstance(expression, str):
        raise ExpressionError('La expresión debe ser texto.', 1)
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError(f'La expresión permite hasta {MAX_EXPRESSION_LENGTH} caracteres.', MAX_EXPRESSION_LENGTH + 1)
    if not expression.strip():
        return '', []
    return Parser(expression).parse()


class Parser:
    def __init__(self, expression):
        self.expression = expression
        self.offset = 0
        self.params = []
        self.advance()

    def advance(self):
        while self.offset < len(self.expression) and self.expression[self.offset].isspace():
            self.offset += 1
        self.match = TOKEN.match(self.expression, self.offset)
        if self.match:
            self.offset = self.match.end()
        elif self.offset != len(self.expression):
            self.error('Carácter inesperado o texto entre comillas sin cerrar.')

    def error(self, message):
        raise ExpressionError(message, (self.match.start() if self.match else self.offset) + 1)

    def accept(self, word):
        if self.match and self.match.group().lower() == word:
            self.advance()
            return True
        return False

    def expect(self, word):
        if not self.accept(word):
            self.error(f'Se esperaba {word.upper()}.')

    def parse(self):
        sql = self.any_of(0)
        if self.match:
            self.error('Se esperaba un operador lógico o el fin de la expresión.')
        return sql, self.params

    def any_of(self, depth):
        parts = [self.all_of(depth)]
        while self.accept('or'):
            parts.append(self.all_of(depth))
        return '(' + ' OR '.join(parts) + ')' if len(parts) > 1 else parts[0]

    def all_of(self, depth):
        parts = [self.term(depth)]
        while self.accept('and'):
            parts.append(self.term(depth))
        return '(' + ' AND '.join(parts) + ')' if len(parts) > 1 else parts[0]

    def term(self, depth):
        if depth >= MAX_NESTING:
            self.error('La expresión tiene demasiados niveles de paréntesis o NOT.')
        if self.accept('not'):
            return f'(NOT {self.term(depth + 1)})'
        if self.accept('('):
            inner = self.any_of(depth + 1)
            self.expect(')')
            return inner
        return self.predicate()

    def predicate(self):
        if not self.match or self.match.lastgroup != 'word':
            self.error('Se esperaba un campo.')
        name = self.match.group()
        field = FIELDS.get(name.lower())
        if field is None:
            self.error(f'Campo desconocido «{name}».')
        self.advance()

        if self.accept('is'):
            negate = self.accept('not')
            self.expect('null')
            if field.lookup:
                return self.lookup(field, negate=not negate)
            return f"({field.sql} IS {'NOT ' if negate else ''}NULL)"

        negate = self.accept('not')
        if negate or self.accept('contains'):
            if negate:
                self.expect('contains')
            if field.kind != 'text':
                self.error('CONTAINS solo se admite en campos de texto.')
            value = self.value(field)
            # % funciona como comodín. El resto de los caracteres se busca literalmente.
            pattern = value.replace('!', '!!').replace('_', '!_')
            self.params.append(f'%{pattern}%')
            if field.lookup:
                return self.lookup(field, "value ILIKE %s ESCAPE '!'", negate)
            return f"({field.sql} {'NOT ILIKE' if negate else 'ILIKE'} %s ESCAPE '!')"

        operator = COMPARISONS.get(self.match.group()) if self.match else None
        if not operator:
            self.error('Se esperaba un operador de comparación, CONTAINS o IS NULL.')
        if field.kind == 'text' and operator not in {'=', '<>'}:
            self.error('Los campos de texto admiten =, !=, CONTAINS e IS NULL.')
        self.advance()
        self.params.append(self.value(field))
        if field.lookup:
            return self.lookup(field, 'LOWER(value) = LOWER(%s)', operator == '<>')
        if field.kind == 'text':
            return f'(LOWER({field.sql}) {operator} LOWER(%s))'
        return f'({field.sql} {operator} %s)'

    def value(self, field):
        if field.kind == 'number':
            if not self.match or self.match.lastgroup != 'number':
                self.error('Se esperaba un número entero.')
            number = self.match.group()
            if len(number.lstrip('+-')) > 10:
                self.error('El número está fuera de rango.')
            value = int(number)
            self.advance()
            return value
        if not self.match or self.match.lastgroup != 'string':
            self.error('Se esperaba un valor entre comillas simples.')
        value = self.match.group()[1:-1].replace("''", "'")
        if '\0' in value:
            self.error('El texto contiene un carácter no permitido.')
        if field.kind in {'date', 'dicom_date'}:
            try:
                parsed = date.fromisoformat(value)
                if parsed.isoformat() != value:
                    raise ValueError
                value = parsed.isoformat().replace('-', '') if field.kind == 'dicom_date' else parsed
            except ValueError:
                self.error('La fecha debe tener formato AAAA-MM-DD y ser válida.')
        self.advance()
        return value

    @staticmethod
    def lookup(field, condition=None, negate=False):
        where = f' WHERE {condition}' if condition else ''
        return f"({'NOT ' if negate else ''}EXISTS (SELECT 1 FROM ({field.sql}) values_to_match{where}))"
