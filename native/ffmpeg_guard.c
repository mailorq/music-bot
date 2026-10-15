#define _GNU_SOURCE
#include <errno.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    if (argc < 1 || argv[0] == NULL) {
        return 64;
    }
    const char *name = strrchr(argv[0], '/');
    name = name == NULL ? argv[0] : name + 1;
    const char *target;
    if (strcmp(name, "ffmpeg") == 0) {
        target = "/usr/bin/ffmpeg";
    } else if (strcmp(name, "ffprobe") == 0) {
        target = "/usr/bin/ffprobe";
    } else if (strcmp(name, "python-guard") == 0) {
        target = "/app/.venv/bin/python";
    } else if (strcmp(name, "deno") == 0) {
        target = "/usr/local/libexec/deno";
    } else {
        return 64;
    }
    pid_t parent = getppid();
    const char *owner = getenv("MUSIC_BOT_PARENT_PID");
    if (owner != NULL) {
        char *end;
        errno = 0;
        long expected = strtol(owner, &end, 10);
        if (errno != 0 || *owner == '\0' || *end != '\0' || expected < 1 ||
            expected > INT_MAX || parent != (pid_t)expected) {
            return 70;
        }
    }
    sigset_t blocked, original;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGCHLD);
    sigaddset(&blocked, SIGTERM);
    sigaddset(&blocked, SIGINT);
    sigaddset(&blocked, SIGHUP);
    if (sigprocmask(SIG_BLOCK, &blocked, &original) != 0) {
        return 70;
    }
    struct sigaction normal = {0};
    normal.sa_handler = SIG_DFL;
    sigemptyset(&normal.sa_mask);
    const int signals[] = {SIGCHLD, SIGTERM, SIGINT, SIGHUP};
    for (size_t i = 0; i < sizeof(signals) / sizeof(signals[0]); i++) {
        if (sigaction(signals[i], &normal, NULL) != 0) {
            return 70;
        }
    }
    if (prctl(PR_SET_CHILD_SUBREAPER, 1) != 0 ||
        prctl(PR_SET_PDEATHSIG, SIGTERM) != 0 || getppid() != parent) {
        return 70;
    }
    pid_t supervisor = getpid();
    pid_t child = fork();
    if (child < 0) {
        return 70;
    }
    if (child == 0) {
        if (prctl(PR_SET_PDEATHSIG, SIGKILL) != 0 || getppid() != supervisor ||
            setpgid(0, 0) != 0) {
            _exit(70);
        }
        char child_owner[32];
        snprintf(child_owner, sizeof(child_owner), "%ld", (long)getpid());
        if (setenv("MUSIC_BOT_PARENT_PID", child_owner, 1) != 0 ||
            sigprocmask(SIG_SETMASK, &original, NULL) != 0) {
            _exit(70);
        }
        // python locates its virtualenv relative to argv[0]
        argv[0] = (char *)target;
        execv(target, argv);
        _exit(71);
    }
    for (;;) {
        siginfo_t info = {0};
        if (waitid(P_PID, child, &info, WEXITED | WNOWAIT | WNOHANG) != 0 ||
            info.si_pid == child) {
            break;
        }
        int received = sigwaitinfo(&blocked, NULL);
        if (received == SIGTERM || received == SIGINT || received == SIGHUP ||
            (received < 0 && errno != EINTR)) {
            break;
        }
    }
    // the unreaped root reserves its pid until group termination is issued
    kill(child, SIGKILL);
    kill(-child, SIGKILL);
    int result = 70;
    for (;;) {
        int status;
        pid_t reaped = waitpid(-1, &status, 0);
        if (reaped == child) {
            result = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
        } else if (reaped < 0 && errno != EINTR) {
            return result;
        }
    }
}
