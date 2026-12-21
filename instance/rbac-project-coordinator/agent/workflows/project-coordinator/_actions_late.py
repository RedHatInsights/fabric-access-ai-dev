"""Lazily resolve the actions module.

actions.py imports every split module at load time, and those modules need
actions helpers only inside function bodies. Importing actions at their
module level recreated a cycle: importing a split module first made actions
execute `from <module> import ...` against the partially initialized module.
The proxy defers the import to first attribute access, which only happens
after both modules finished initializing, so any import order works.
"""


class ActionsProxy:
    def __getattr__(self, name):
        import actions

        return getattr(actions, name)


actions = ActionsProxy()
