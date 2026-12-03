# Orbit's X11 for a Linux Station that lacks its own, under /x11: Xvfb with xkbcomp and the
# XKB data, the window manager JWM with its configuration, a session bus (dbus-daemon), and
# the shared libraries these and Cua Driver need. The station Provider copies it into the
# framework it installs on such a machine and runs each piece the machine lacks from there
# (packages/orbit-run/src/orbit/run/providers/station/linux.py). Nothing runs this image.
#
# Built on Ubuntu 22.04, so it needs glibc 2.35 or later and no other library of the
# machine's: every binary finds its libraries beside it ($ORIGIN), from any directory.
ARG XSERVER=21.1.26
ARG DBUS=1.16.6
ARG XKBCOMP=1.4.7
ARG JWM=2.4.6

FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS x11

ARG XSERVER
ARG XSERVER_SHA256=c8609f9cdafde14de7ec7cb406dac9507add1d536df8d3c3e3d3d9c1cd864066
ARG XKBCOMP
ARG XKBCOMP_SHA256=0a288114e5f44e31987042c79aecff1ffad53a8154b8ec971c24a69a80f81f77
ARG DBUS
ARG DBUS_SHA256=b22886548ec21a2a8347b47f32f0b97ec911c4cac86c421dc1e9ac52ed4d354a
ARG JWM
ARG JWM_SHA256=b5871ec28317594b3fa22b83ed5524cc911d498c455eaab3ae68def195dd802d

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential pkg-config meson ninja-build curl ca-certificates xz-utils patchelf \
        x11proto-dev xtrans-dev libpixman-1-dev libxkbfile-dev libxfont-dev libxau-dev \
        libxdmcp-dev libxcvt-dev libmd-dev libx11-dev libxext-dev libexpat1-dev \
        xkb-data libxi6 libxkbcommon0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN curl -fsSLo xserver.tar.xz \
        "https://www.x.org/releases/individual/xserver/xorg-server-${XSERVER}.tar.xz" \
    && echo "${XSERVER_SHA256}  xserver.tar.xz" | sha256sum -c - \
    && curl -fsSLo xkbcomp.tar.xz \
        "https://www.x.org/releases/individual/app/xkbcomp-${XKBCOMP}.tar.xz" \
    && echo "${XKBCOMP_SHA256}  xkbcomp.tar.xz" | sha256sum -c - \
    && curl -fsSLo dbus.tar.xz "https://dbus.freedesktop.org/releases/dbus/dbus-${DBUS}.tar.xz" \
    && echo "${DBUS_SHA256}  dbus.tar.xz" | sha256sum -c - \
    && curl -fsSLo jwm.tar.xz \
        "https://github.com/joewing/jwm/releases/download/v${JWM}/jwm-${JWM}.tar.xz" \
    && echo "${JWM_SHA256}  jwm.tar.xz" | sha256sum -c - \
    && for archive in xserver xkbcomp dbus jwm; do tar -xf "$archive.tar.xz"; done

# Xvfb alone, listening on local sockets alone, with only its built-in fonts. It runs xkbcomp
# from its PATH rather than a directory fixed at build: the framework's own is on it where
# the machine has none.
RUN cd "xorg-server-${XSERVER}" \
    && sed -i 's/^const char \*XkbBinDirectory = XKB_BIN_DIRECTORY;$/const char *XkbBinDirectory = NULL;/' \
        xkb/xkbInit.c \
    && grep -q '^const char \*XkbBinDirectory = NULL;$' xkb/xkbInit.c \
    && meson setup build --prefix=/x11 --buildtype=release \
        -Dxorg=false -Dxephyr=false -Dxnest=false -Dxwin=false -Dxquartz=false -Dxvfb=true \
        -Dglx=false -Dglamor=false -Ddri1=false -Ddri2=false -Ddri3=false -Ddrm=false \
        -Dudev=false -Dudev_kms=false -Dhal=false -Dsystemd_logind=false -Dxselinux=false \
        -Dxdmcp=false -Dxdm-auth-1=false -Dsecure-rpc=false -Dlisten_tcp=false \
        -Dlisten_unix=true -Dlisten_local=true -Dlibunwind=false -Dsha1=libmd \
        -Ddefault_font_path=built-ins -Dxkb_output_dir=/tmp -Ddocs=false -Ddevel-docs=false \
        -Ddocs-pdf=false -Ddtrace=false -Dsuid_wrapper=false -Dpciaccess=false \
    && ninja -C build hw/vfb/Xvfb \
    && install -D -s build/hw/vfb/Xvfb /out/x11/bin/Xvfb

# The keymap compiler Xvfb runs. Its -R, which Xvfb passes the XKB data's directory with,
# reads that directory only from 1.4.5 on: Ubuntu 22.04's 1.4.3 looked in its own alone.
RUN cd "xkbcomp-${XKBCOMP}" \
    && ./configure --prefix=/x11 \
    && make -j"$(nproc)" \
    && install -D -s xkbcomp /out/x11/bin/xkbcomp

# The session bus daemon, without the security modules and init system a machine may lack,
# taking the machine's own session bus services and local configuration, as its own would.
RUN cd "dbus-${DBUS}" \
    && meson setup build --prefix=/usr --sysconfdir=/etc --localstatedir=/var \
        --buildtype=release \
        -Dselinux=disabled -Dapparmor=disabled -Dlibaudit=disabled -Dsystemd=disabled \
        -Dx11_autolaunch=disabled -Dlaunchd=disabled -Dkqueue=disabled -Dqt_help=disabled \
        -Ddoxygen_docs=disabled -Dducktype_docs=disabled -Dxml_docs=disabled \
        -Dmodular_tests=disabled -Dinstalled_tests=false -Duser_session=false -Dtools=false \
        -Dsession_socket_dir=/tmp \
    && meson install -C build --destdir /stage \
    && install -D -s /stage/usr/bin/dbus-daemon /out/x11/bin/dbus-daemon \
    && install -D -s "$(find /stage -name libdbus-1.so.3)" /out/x11/lib/libdbus-1.so.3 \
    && install -D -m 644 /stage/usr/share/dbus-1/session.conf /out/x11/share/dbus-1/session.conf

# The window manager, with the X server's core fonts and nothing else to draw with.
RUN cd "jwm-${JWM}" \
    && ./configure --prefix=/x11 --disable-nls --disable-icons --disable-png --disable-jpeg \
        --disable-cairo --disable-rsvg --disable-xft --disable-xrender --disable-pango \
        --disable-xpm --disable-xinerama --disable-xmu --disable-confirm \
    && make -j"$(nproc)" \
    && install -D -s src/jwm /out/x11/bin/jwm
COPY jwmrc /out/x11/etc/jwmrc

# The XKB data from Ubuntu, then every library the binaries and Cua Driver (libX11, libXi,
# libxkbcommon) need but glibc's own and the C++ runtime, which every machine has, each found
# beside its user.
RUN mkdir -p /out/x11/share/X11 \
    && cp -a /usr/share/X11/xkb /out/x11/share/X11/xkb \
    && find /out/x11/share/X11/xkb -type l -delete \
    && cd "/usr/lib/$(gcc -dumpmachine)" \
    && driver="libX11.so.6 libXi.so.6 libxkbcommon.so.0" \
    && needed=$( { ls $driver && LD_LIBRARY_PATH=/out/x11/lib ldd /out/x11/bin/* $driver \
            | awk '$2 == "=>" && $3 ~ /^\// && $3 !~ /^\/out\// {print $3}' \
            | xargs -n 1 basename; } | sort -u \
        | grep -v -E '^(libc|libm|libdl|libpthread|librt|libresolv|libutil|ld-linux.*|libgcc_s|libstdc\+\+)\.so') \
    && cp -L $needed /out/x11/lib/ \
    && for binary in /out/x11/bin/*; do patchelf --set-rpath '$ORIGIN/../lib' "$binary"; done \
    && for library in /out/x11/lib/*; do patchelf --set-rpath '$ORIGIN' "$library"; done \
    && ! LD_LIBRARY_PATH= ldd /out/x11/bin/* /out/x11/lib/* | grep 'not found'

FROM scratch

COPY --from=x11 /out/x11 /x11/

ARG XSERVER
ARG XKBCOMP
ARG DBUS
ARG JWM
LABEL org.opencontainers.image.source="https://github.com/AgentsLastExam/orbit" \
      org.opencontainers.image.description="X11 for a Linux Station that lacks its own" \
      orbit.role="framework" \
      orbit.xserver.version="${XSERVER}" \
      orbit.xkbcomp.version="${XKBCOMP}" \
      orbit.dbus.version="${DBUS}" \
      orbit.jwm.version="${JWM}"
