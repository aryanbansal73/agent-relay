def normalize(value):
    # The underlying issue is two calls away from the eventual traceback.
    return value.strip().lower()


def make_report(value):
    return render(normalize(value))


def render(value):
    return "<p>" + value + "</p>"
