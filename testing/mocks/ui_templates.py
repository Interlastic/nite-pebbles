import discord

class Template:
    def message(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def success(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def error(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def warning(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def confirm(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def loading(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def info(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def warning_actions(self, *args, **kwargs):
        return discord.ui.LayoutView()
    def __getattr__(self, name):
        def _method(*args, **kwargs):
            return discord.ui.LayoutView()
        return _method

template = Template()

