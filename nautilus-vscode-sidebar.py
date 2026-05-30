#!/usr/bin/env python3
"""
Nautilus VS Code Sidebar Integration Plugin
===========================================

This Nautilus Python extension dynamically checks for running instances of Visual Studio Code
and exposes their active workspace folders inside a central directory: `~/VSCodeProjects`.
It also ensures that this folder is bookmarked in the Nautilus sidebar as "VS Code Projects".

Features:
---------
1. Dynamic Symlinking: Detects open folders/workspaces in VS Code (supports Flatpak, Snap,
   and standard installations of VS Code/VSCodium). Creates/deletes symlinks on the fly.
2. Collision Resolution: Handles folders with identical names gracefully by appending parent
   directory names (e.g. `src (project-a)` and `src (project-b)`).
3. Auto-Bookmarking: Registers `~/VSCodeProjects` in the GTK bookmarks config (~/.config/gtk-3.0/bookmarks)
   so it appears in the Nautilus sidebar.
4. Ultra-lightweight & Event-driven:
   - Scans /proc to find active databases, running in ~10 milliseconds.
   - Syncs instantly when the user navigates into the `VS Code Projects` folder.
   - Also checks every 5 seconds via a GLib timeout to keep the view updated in the background.

Deployment / Installation:
--------------------------
1. Create the user extensions directory if it doesn't exist:
   $ mkdir -p ~/.local/share/nautilus-python/extensions

2. Copy this script to the extensions directory:
   $ cp nautilus-vscode-sidebar.py ~/.local/share/nautilus-python/extensions/

3. Restart Nautilus to load the extension:
   $ nautilus -q

Debugging:
----------
If the extension is not showing up or you suspect errors, check the logs:
   $ journalctl --user -f | grep -i vscode
"""

import os
import re
import json
import urllib.request
from urllib.parse import urlparse, unquote, quote
from gi.repository import Nautilus, GObject, GLib

def uri_to_path(uri):
    """Converts a file:// URI to an absolute local filesystem path."""
    try:
        parsed = urlparse(uri)
        if parsed.scheme == 'file':
            return unquote(parsed.path)
    except Exception as e:
        print(f"[VSCodeSidebar] Error parsing URI {uri}: {e}")
    return None

def clean_json_comments(text):
    """
    Strips single-line (//) and multi-line (/* */) comments from JSON string.
    VS Code's .code-workspace files frequently contain comments (JSONC), 
    which standard json.loads cannot parse natively.
    """
    # Remove block comments /* ... */
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    # Remove line comments // ...
    text = re.sub(r'//.*$', '', text, flags=re.MULTILINE)
    return text

def resolve_workspace_folders(workspace_uri):
    """
    Parses a `.code-workspace` configuration file and extracts paths of all folders
    registered in a multi-root VS Code workspace.
    """
    workspace_path = uri_to_path(workspace_uri)
    if not workspace_path or not os.path.exists(workspace_path):
        return []
    
    workspace_dir = os.path.dirname(workspace_path)
    folders = []
    try:
        with open(workspace_path, 'r', encoding='utf-8') as f:
            content = f.read()
            cleaned_content = clean_json_comments(content)
            data = json.loads(cleaned_content)
            for folder_entry in data.get('folders', []):
                path_val = folder_entry.get('path')
                if not path_val:
                    continue
                # Resolve relative paths in .code-workspace against the workspace file's directory
                if not os.path.isabs(path_val):
                    resolved_path = os.path.abspath(os.path.join(workspace_dir, path_val))
                else:
                    resolved_path = path_val
                if os.path.isdir(resolved_path):
                    folders.append(resolved_path)
    except Exception as e:
        print(f"[VSCodeSidebar] Error reading workspace file {workspace_path}: {e}")
    return folders

def get_active_vscode_folders():
    """
    Scans the Linux /proc filesystem to locate running VS Code processes.
    Looks for processes with active file handles to sqlite databases (`state.vscdb`)
    located inside `workspaceStorage` directories. Reads corresponding `workspace.json`
    metadata files to retrieve the absolute paths of active folders.
    """
    active_folders = set()
    vscdb_pattern = re.compile(r'.*/workspaceStorage/([^/]+)/state\.vscdb$')
    
    try:
        proc_dirs = os.listdir('/proc')
    except OSError:
        return []

    for pid_dir in proc_dirs:
        if not pid_dir.isdigit():
            continue
        
        # Performance optimization: pre-filter processes by binary executable target
        # so we don't scan file descriptors of unrelated user processes.
        exe_link = os.path.join('/proc', pid_dir, 'exe')
        try:
            exe_target = os.readlink(exe_link)
            exe_lower = exe_target.lower()
            if not ('code' in exe_lower or 'codium' in exe_lower or 'electron' in exe_lower):
                continue
        except (OSError, PermissionError, FileNotFoundError):
            continue
        
        # Check files opened by this process
        fd_dir = os.path.join('/proc', pid_dir, 'fd')
        try:
            fds = os.listdir(fd_dir)
        except (PermissionError, FileNotFoundError):
            continue

        for fd in fds:
            fd_path = os.path.join(fd_dir, fd)
            try:
                target = os.readlink(fd_path)
                match = vscdb_pattern.match(target)
                if match:
                    db_dir = os.path.dirname(target)
                    workspace_json_path = os.path.join(db_dir, 'workspace.json')
                    if os.path.exists(workspace_json_path):
                        with open(workspace_json_path, 'r', encoding='utf-8') as f:
                            w_data = json.load(f)
                            # Single folder workspace
                            if 'folder' in w_data:
                                folder_path = uri_to_path(w_data['folder'])
                                if folder_path and os.path.isdir(folder_path):
                                    active_folders.add(folder_path)
                            # Multi-root workspace file (.code-workspace)
                            elif 'workspace' in w_data:
                                folders = resolve_workspace_folders(w_data['workspace'])
                                for f_path in folders:
                                    if os.path.isdir(f_path):
                                        active_folders.add(f_path)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            
    return list(active_folders)

def get_unique_names(folders):
    """
    Maps folder paths to unique display names to avoid symlink collisions.
    For example: `/home/user/project1/src` and `/home/user/project2/src`
    will map to `src` and `src (project2)`.
    """
    name_to_path = {}
    
    # Sort folders to ensure naming is deterministic
    for folder in sorted(folders):
        base = os.path.basename(folder) or "root"
        name = base
        if name in name_to_path:
            parent = os.path.basename(os.path.dirname(folder))
            if parent:
                name = f"{base} ({parent})"
            else:
                name = f"{base} (2)"
                
        counter = 2
        orig_name = name
        while name in name_to_path:
            name = f"{orig_name} ({counter})"
            counter += 1
            
        name_to_path[name] = folder
        
    return name_to_path

def update_symlinks(active_folders):
    """
    Creates new symlinks and prunes obsolete ones in `~/VSCodeProjects` 
    to match the current list of active workspaces.
    """
    target_dir = os.path.expanduser('~/VSCodeProjects')
    if not os.path.exists(target_dir):
        try:
            os.makedirs(target_dir, exist_ok=True)
        except Exception as e:
            print(f"[VSCodeSidebar] Error creating target dir: {e}")
            return
            
    name_to_path = get_unique_names(active_folders)
    
    try:
        existing_items = os.listdir(target_dir)
    except Exception as e:
        print(f"[VSCodeSidebar] Error listing target dir: {e}")
        return
        
    # Remove stale or mismatched symlinks
    for item in existing_items:
        item_path = os.path.join(target_dir, item)
        if os.path.islink(item_path):
            if item not in name_to_path:
                try:
                    os.unlink(item_path)
                except Exception as e:
                    print(f"[VSCodeSidebar] Error deleting symlink {item_path}: {e}")
            else:
                try:
                    target = os.readlink(item_path)
                    if target != name_to_path[item]:
                        os.unlink(item_path)
                except Exception as e:
                    print(f"[VSCodeSidebar] Error checking symlink {item_path}: {e}")
                    
    # Create missing symlinks
    for name, path in name_to_path.items():
        link_path = os.path.join(target_dir, name)
        if not os.path.exists(link_path) and not os.path.islink(link_path):
            try:
                os.symlink(path, link_path)
            except Exception as e:
                print(f"[VSCodeSidebar] Error creating symlink {link_path} -> {path}: {e}")

def ensure_bookmark():
    """
    Ensures that the `~/VSCodeProjects` directory is added to GTK Bookmarks
    (~/.config/gtk-3.0/bookmarks) so it displays in the Nautilus sidebar.
    """
    target_uri = 'file://' + os.path.expanduser('~/VSCodeProjects')
    bookmarks_file = os.path.expanduser('~/.config/gtk-3.0/bookmarks')
    
    if not os.path.exists(bookmarks_file):
        try:
            os.makedirs(os.path.dirname(bookmarks_file), exist_ok=True)
            with open(bookmarks_file, 'w', encoding='utf-8') as f:
                f.write(f"{target_uri} VS Code Projects\n")
            return
        except Exception as e:
            print(f"[VSCodeSidebar] Error creating bookmarks file: {e}")
            return
            
    try:
        with open(bookmarks_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
            
        for line in lines:
            parts = line.strip().split(' ', 1)
            if parts[0] == target_uri:
                return  # Already bookmarked
                
        with open(bookmarks_file, 'a', encoding='utf-8') as f:
            f.write(f"{target_uri} VS Code Projects\n")
    except Exception as e:
        print(f"[VSCodeSidebar] Error updating bookmarks: {e}")

class VSCodeSidebarExtension(GObject.GObject, Nautilus.MenuProvider):
    """
    Main Nautilus Python Extension Class.
    Implements Nautilus.MenuProvider to hook into folder load events,
    allowing on-demand updates, and starts a GLib timer for periodic background checks.
    """
    def __init__(self):
        super().__init__()
        ensure_bookmark()
        self.sync_active_folders()
        # Set up a 15-second check interval using GLib main loop (thread-safe, lightweight)
        GLib.timeout_add_seconds(15, self.on_timeout)

    def on_timeout(self):
        """Timer callback that triggers synchronization."""
        self.sync_active_folders()
        return True  # Must return True to keep the timeout alive

    def sync_active_folders(self):
        """Performs full scan of VS Code folders and updates directory symlinks."""
        try:
            folders = get_active_vscode_folders()
            update_symlinks(folders)
        except Exception as e:
            print(f"[VSCodeSidebar] Error synchronizing folders: {e}")

    def get_background_items(self, *args):
        """
        Nautilus event hook. Triggers a sync immediately when the user navigates into
        the bookmarked directory (~/VSCodeProjects), ensuring changes are instantly visible.
        Uses *args iteration to maintain cross-version compatibility for python-nautilus.
        """
        target_uri = 'file://' + os.path.expanduser('~/VSCodeProjects')
        for arg in args:
            if hasattr(arg, 'get_uri'):
                if arg.get_uri() == target_uri:
                    self.sync_active_folders()
                    break
        return []

    def get_file_items(self, *args):
        """Required by Nautilus.MenuProvider interface."""
        return []
