"""Encrypted, locally controlled binding for one dedicated Telegram chat."""

from dataclasses import asdict, dataclass, field, replace
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile


class BindingError(RuntimeError):
    pass


@dataclass(frozen=True)
class SavedConversation:
    workspace: str
    read_only: bool
    network_hosts: tuple[str, ...]
    thread_id: str | None = None
    pending: bool = False
    model: str | None = None

    def __post_init__(self):
        if (not isinstance(self.workspace, str) or not Path(self.workspace).is_absolute()
                or type(self.read_only) is not bool or type(self.pending) is not bool
                or not isinstance(self.network_hosts, tuple)
                or any(not isinstance(host, str) or not host for host in self.network_hosts)
                or tuple(sorted(set(self.network_hosts))) != self.network_hosts
                or (self.thread_id is not None and (not isinstance(self.thread_id, str) or not 0 < len(self.thread_id) <= 256))
                or (self.pending and self.thread_id is None)
                or (self.model is not None and (not isinstance(self.model, str) or not 0 < len(self.model) <= 200
                                               or not self.model.isprintable()))):
            raise BindingError("Invalid saved Codex conversation")

    def matches(self, workspace: Path, read_only: bool, network_hosts):
        return (self.workspace, self.read_only, self.network_hosts) == (
            str(workspace), read_only, tuple(sorted(set(network_hosts))))

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, dict) or not isinstance(record.get("network_hosts"), list):
            raise BindingError("Invalid saved Codex conversation")
        return cls(**{**record, "network_hosts": tuple(record["network_hosts"])})


@dataclass(frozen=True)
class ChatBinding:
    bot_id: int
    account_id: int
    connection_id: str
    chat_id: int
    operator_id: int
    last_message_id: int
    conversation: SavedConversation | None = None
    status_message_id: int | None = None
    conversations: dict[str, SavedConversation] = field(default_factory=dict)

    def __post_init__(self):
        if (not all(type(value) is int and value > 0 for value in (
                self.bot_id, self.account_id, self.chat_id, self.operator_id, self.last_message_id))
                or self.chat_id != self.operator_id or self.account_id == self.operator_id
                or not isinstance(self.connection_id, str) or not 0 < len(self.connection_id) <= 512
                or (self.conversation is not None and not isinstance(self.conversation, SavedConversation))
                or (self.status_message_id is not None and (type(self.status_message_id) is not int
                                                           or self.status_message_id <= 0))
                or not isinstance(self.conversations, dict)
                or any(not isinstance(value, SavedConversation) or key != value.workspace
                       for key, value in self.conversations.items())):
            raise BindingError("Invalid chat binding")

    def conversation_for(self, workspace: Path):
        if self.conversation is not None and self.conversation.workspace == str(workspace):
            return self.conversation
        return self.conversations.get(str(workspace))

    def with_conversation(self, conversation: SavedConversation):
        conversations = dict(self.conversations)
        if self.conversation is not None:
            conversations[self.conversation.workspace] = self.conversation
        conversations[conversation.workspace] = conversation
        return replace(self, conversation=conversation, conversations=conversations)

    def advance(self, message_id: int):
        if type(message_id) is not int or message_id <= self.last_message_id:
            raise BindingError("Message is older than or already covered by the saved binding")
        return replace(self, last_message_id=message_id)


def _private_directory(path: Path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BindingError("Binding directories must be private and owned by the operator")


def _private_open(path: Path, flags: int):
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise BindingError("Binding files must be private and owned by the operator")
    return fd


def _read_private(path: Path, limit: int) -> bytes:
    with os.fdopen(_private_open(path, os.O_RDONLY), "rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise BindingError("Unexpected binding file size")
    return data


def _sync_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BindingStore:
    def __init__(self, state_dir: Path, key_dir: Path):
        self.state_dir = state_dir
        self.key_dir = key_dir
        self.path = state_dir / "binding.fernet"
        self.key_path = key_dir / "binding.key"
        self._lock = None
        self._cipher = None

    @classmethod
    def default(cls):
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return cls(state / "codex-telegram-bridge", config / "codex-telegram-bridge")

    def __enter__(self):
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            raise BindingError("Install cryptography to use the encrypted Telegram binding") from None
        try:
            _private_directory(self.state_dir)
            _private_directory(self.key_dir)
            if self.state_dir.resolve() == self.key_dir.resolve():
                raise BindingError("Store binding data and its key in separate directories")
            self._lock = _private_open(self.state_dir / "binding.lock", os.O_CREAT | os.O_RDWR)
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                key = _read_private(self.key_path, 128)
            except FileNotFoundError:
                if self.path.exists() or self.path.is_symlink():
                    raise BindingError("Existing binding key is missing") from None
                key = Fernet.generate_key()
                with os.fdopen(_private_open(self.key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "wb") as file:
                    file.write(key)
                    file.flush()
                    os.fsync(file.fileno())
                _sync_directory(self.key_dir)
            self._cipher = Fernet(key)
        except (OSError, ValueError, BindingError) as error:
            self.__exit__(None, None, None)
            if isinstance(error, BindingError):
                raise
            raise BindingError("Could not open private Telegram binding") from None
        return self

    def __exit__(self, *_):
        self._cipher = None
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def load(self) -> ChatBinding | None:
        from cryptography.fernet import InvalidToken

        try:
            try:
                encrypted = _read_private(self.path, 1024 * 1024)
            except FileNotFoundError:
                return None
            record = json.loads(self._cipher.decrypt(encrypted))
            if not isinstance(record, dict) or record.pop("version", None) != 1:
                raise BindingError("Unsupported Telegram binding format")
            if record.get("conversation") is not None:
                record["conversation"] = SavedConversation.from_record(record["conversation"])
            conversations = record.get("conversations", {})
            if not isinstance(conversations, dict):
                raise BindingError("Invalid saved project conversations")
            record["conversations"] = {key: SavedConversation.from_record(value) for key, value in conversations.items()}
            return ChatBinding(**record)
        except (OSError, InvalidToken, ValueError, TypeError):
            raise BindingError("Could not verify the saved Telegram binding") from None

    def save(self, binding: ChatBinding):
        encrypted = self._cipher.encrypt(json.dumps({"version": 1, **asdict(binding)}).encode())
        if len(encrypted) > 1024 * 1024:
            raise BindingError("Saved project conversations exceed the binding size limit")
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".binding-", dir=self.state_dir, delete=False) as file:
                temp_path = Path(file.name)
                file.write(encrypted)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
            _sync_directory(self.state_dir)
        except OSError:
            raise BindingError("Could not save Telegram binding") from None
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
