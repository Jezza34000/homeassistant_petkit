# Contribution guidelines

Contributing to this project should be as easy and transparent as possible, whether it's:

- Reporting a bug
- Discussing the current state of the code
- Submitting a fix
- Proposing new features

## Github is used for everything

Github is used to host code, to track issues and feature requests, as well as accept pull requests.

Pull requests are the best way to propose changes to the codebase.

1. Fork the repo and create your branch from `main`.
2. If you've changed something, update the documentation.
3. Run the pre-commit checks described below.
4. Test your contribution.
5. Issue that pull request!

## Any contributions you make will be under the MIT Software License

In short, when you submit code changes, your submissions are understood to be under the same [MIT License](http://choosealicense.com/licenses/mit/) that covers the project. Feel free to contact the maintainers if that's a concern.

## Report bugs using Github's [issues](../../issues)

GitHub issues are used to track public bugs.
Report a bug by [opening a new issue](../../issues/new/choose); it's that easy!

## Write bug reports with detail, background, and sample code

**Great Bug Reports** tend to have:

- A quick summary and/or background
- Steps to reproduce
  - Be specific!
  - Give sample code if you can.
- What you expected would happen
- What actually happens
- Notes (possibly including why you think this might be happening, or stuff you tried that didn't work)

People _love_ thorough bug reports. I'm not even kidding.

## Use a Consistent Coding Style

The pull request workflow uses Python 3.14 and the `precommit` tox environment
from [pyproject.toml](pyproject.toml). In an activated Python 3.14 virtual
environment, run these commands from the repository root:

```bash
python -m pip install tox pytest
python -m tox -e precommit
```

## Test feeding schedule changes

The [schedule tests](tests/test_schedule.py) exercise weekday conversion, portion
sizes and plan updates without a feeder or a running Home Assistant instance.
In the same environment, run:

```bash
python -m unittest discover -s tests
```

## License

By contributing, you agree that your contributions will be licensed under its MIT License.
