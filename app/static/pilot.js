{
    const code = window.location.hash.slice(1);
    if (/^[A-Za-z0-9_-]{32}$/.test(code)) {
        document.querySelector("#pilot-code").value = code;
        window.history.replaceState(null, "", "/pilot");
    }
}
