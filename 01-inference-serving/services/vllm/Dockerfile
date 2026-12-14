# vLLM for this machine's GPU, plus the vLLM project's own plugin for GGUF weights. Local only: on
# EC2 the launch template runs the unchanged vLLM image.
#
# It copies nothing from the repository, so its own directory is the build context:
#   docker build -t ai-systems-lab/vllm:local 01-inference-serving/services/vllm
# No BuildKit-only syntax: it must build with Docker's older builder too.
#
# vLLM and the plugin have to match. This is v0.31.0, the newest release that this plugin commit
# loads in: v0.32.0 removed a module it imports. It is also built for CUDA 13.0, which driver
# 580 supports, while v0.35.0 asks for 13.2. Change both pins together.
ARG VLLM_IMAGE=vllm/vllm-openai@sha256:c1c9f6fd5c109ba7f0546a59f5b2f15fb87f64c77782e90a27b648b42a8e67c3

FROM ${VLLM_IMAGE} AS build
# A commit, because the plugin's last release (0.0.5) can't load hybrid-attention models.
ADD https://codeload.github.com/vllm-project/vllm-gguf-plugin/tar.gz/497542d12327a67f806345438238ea702cadd824 /dl/plugin.tar.gz
ADD https://files.pythonhosted.org/packages/b3/bb/d71d6da82763528c2c2ed6b59a9d6142c6595545a4c448e2085d155e88c2/gguf-0.19.0-py3-none-any.whl /wheels/gguf-0.19.0-py3-none-any.whl
RUN printf '%s\n' \
      "b4279f2919c30a98e523b5527c6c62367e66f23ca59486abacf8523c7f6ddbf0  /dl/plugin.tar.gz" \
      "70bcd10edfe697fb2dad6e40af2234b9d8ece9a41a99761405121ebda1c3c1cd  /wheels/gguf-0.19.0-py3-none-any.whl" \
      | sha256sum --check --strict \
    && mkdir /src && tar -xzf /dl/plugin.tar.gz -C /src --strip-components=1
# The GPU code is compiled for these architectures only: 8.6 is the A10G, 8.9 the 4090 and L4.
ENV TORCH_CUDA_ARCH_LIST="8.6 8.9"
RUN cd /src \
    && uv pip install --system --break-system-packages "setuptools==80.10.2" "wheel==0.45.1" \
    && uv build --wheel --no-build-isolation -o /wheels . \
    && chmod 644 /wheels/*.whl

FROM ${VLLM_IMAGE}
COPY --from=build /wheels/ /wheels/
RUN uv pip install --system --break-system-packages --no-deps --no-index /wheels/*.whl
# The root file system is read-only at run time, so vLLM's caches go to /tmp as well.
ENV HOME=/tmp
USER 10001:10001
