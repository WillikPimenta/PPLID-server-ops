"""Conservative, explicit PostgreSQL capacity planning for two web slots.

This is an admission estimate, not a connection pool or an observed DB limit.
Background allocation must include ORM aliases, robot subprocesses, heartbeats
and dedicated advisory-lock sessions at the configured maximum concurrency.
"""


def connection_budget(bg, business_threads):
    # Frontend readiness currently shares the DB check and may run in any of
    # its four threads. Static responses themselves do not open DB sessions.
    web_threads = 2 * (business_threads + 2 + 4)
    raw = bg.get('databaseConnectionBudget')
    if raw is None:
        return {'configured': False, 'webThreadsAcrossSlots': web_threads,
                'reason': 'PostgreSQL limit and background allocation have not been provided'}
    if not isinstance(raw, dict):
        raise ValueError('databaseConnectionBudget must be an object')
    fields = ('maxConnections', 'reservedConnections', 'aliasesPerWebThread',
              'backgroundConnections', 'maintenanceConnections')
    for field in fields:
        minimum = 1 if field in ('maxConnections', 'aliasesPerWebThread') else 0
        if type(raw.get(field)) is not int or raw[field] < minimum:
            raise ValueError(f'databaseConnectionBudget.{field} must be an integer >= {minimum}')
    web = web_threads * raw['aliasesPerWebThread']
    required = web + sum(raw[field] for field in (
        'reservedConnections', 'backgroundConnections', 'maintenanceConnections'))
    if required > raw['maxConnections']:
        raise ValueError(f'PostgreSQL connection budget exceeds capacity: {required} > {raw["maxConnections"]}')
    return {'configured': True, **{field: raw[field] for field in fields},
            'webThreadsAcrossSlots': web_threads, 'webConnections': web,
            'requiredConnections': required, 'remainingConnections': raw['maxConnections'] - required,
            'webConnectionPolicy': 'close-after-response'}
