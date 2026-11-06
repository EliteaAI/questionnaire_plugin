#!/usr/bin/python3
# coding=utf-8

"""Descriptor route: redacted copy (the proxy secret never leaves the registration call)."""

from pylon.core.tools import web


class Route:
    @web.route("/descriptor")
    def descriptor_route(self):
        return self.public_descriptor()
