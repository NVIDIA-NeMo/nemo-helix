# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Installed next to the pinned Gym openai_model app on a live host."""


def main():
    from responses_api_models.openai_model.app import SimpleModelServer

    from sandboxed_gym.runtime.model_gate import ModelGate

    class BoundModelServer(SimpleModelServer):
        def setup_webserver(self):
            server = super().setup_webserver()
            server.add_middleware(ModelGate)
            return server

    BoundModelServer.run_webserver()


if __name__ == "__main__":
    main()
