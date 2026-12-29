from flask import abort, request

PAGE_SIZE = 100


def record_page():
    page = request.args.get('page', default=1, type=int)
    offset = (page - 1) * PAGE_SIZE
    if offset < 0 or offset > 2**63 - 1:
        abort(400)
    return page, offset
