#!/usr/bin/env python3

"""
Actions Service for BinAssist Actions Tab

Service for managing built-in Binary Ninja analysis actions.
Follows the same patterns as other BinAssist services.
"""

import re
import time
from typing import List, Dict, Any, Optional, Tuple
from .models.action_models import ActionType, ActionProposal, ActionResult
from .binary_context_service import BinaryContextService

# Binary Ninja imports
try:
    import binaryninja as bn
    from binaryninja import BinaryView, Function, Symbol, SymbolType
    log = bn.log.Logger(0, "BinAssist")
except ImportError:
    # Fallback for testing outside Binary Ninja
    class MockLog:
        @staticmethod
        def log_info(msg): print(f"[BinAssist] INFO: {msg}")
        @staticmethod
        def log_error(msg): print(f"[BinAssist] ERROR: {msg}")
        @staticmethod
        def log_warn(msg): print(f"[BinAssist] WARN: {msg}")
    log = MockLog()


class ActionsService:
    """Service for managing built-in Binary Ninja analysis actions"""
    
    def __init__(self, context_service: BinaryContextService):
        self.context_service = context_service
        self._available_actions = self._create_available_actions()
        log.log_info("ActionsService initialized")

    @staticmethod
    def _get_binary_hash(binary_view) -> Optional[str]:
        """Get SHA256 hash of the binary for LLM rename tracking."""
        try:
            import hashlib
            raw_view = None
            if binary_view.file and hasattr(binary_view.file, 'raw') and binary_view.file.raw:
                raw_view = binary_view.file.raw
            if raw_view:
                size = raw_view.end
                data = raw_view.read(0, size)
                return hashlib.sha256(data).hexdigest()
        except Exception:
            pass
        return None

    @staticmethod
    def _resolve_global_symbol(binary_view: BinaryView, name: str) -> Tuple[Optional[int], Optional[Any]]:
        """Resolve a global variable name to (address, SymbolType) on the BinaryView."""
        if binary_view is None or not name:
            return None, None

        # 1. Check existing symbols by raw name or display name
        sym = binary_view.get_symbol_by_raw_name(name)
        if sym is None:
            syms = binary_view.get_symbols_by_name(name)
            sym = syms[0] if syms else None

        if sym is not None:
            return sym.address, sym.type

        # 2. Check Binary Ninja's auto-generated data_<hex> naming pattern
        match = re.fullmatch(r"data_([0-9a-fA-F]+)", name.strip())
        if match:
            addr = int(match.group(1), 16)
            return addr, SymbolType.DataSymbol

        return None, None

    def _create_available_actions(self) -> List[Dict[str, Any]]:
        """Create the list of available actions"""
        return [
            {
                'name': 'Rename Function',
                'description': 'Suggest a better name for the current function',
                'action_type': ActionType.RENAME_FUNCTION
            },
            {
                'name': 'Rename Variable', 
                'description': 'Suggest meaningful names for variables',
                'action_type': ActionType.RENAME_VARIABLE
            },
            {
                'name': 'Retype Variable',
                'description': 'Suggest better types for variables',
                'action_type': ActionType.RETYPE_VARIABLE
            },
            {
                'name': 'Auto Create Struct',
                'description': 'Create structures from offset patterns',
                'action_type': ActionType.AUTO_CREATE_STRUCT
            }
        ]
    
    def get_available_actions(self) -> List[Dict[str, Any]]:
        """Get all available action definitions"""
        return self._available_actions.copy()
    
    def get_function_context(self) -> Optional[Dict[str, Any]]:
        """Get current function context for LLM analysis"""
        try:
            context = self.context_service.get_current_context()
            if context.get("error"):
                log.log_error(f"Cannot get function context: {context['error']}")
                return None
            
            return context
            
        except Exception as e:
            log.log_error(f"Error getting function context: {e}")
            return None
    
    def apply_action(self, proposal: ActionProposal) -> ActionResult:
        """Apply an action proposal to the binary"""
        try:
            # Get current context and function
            context = self.context_service.get_current_context()
            if context.get("error"):
                return ActionResult(
                    success=False,
                    message="Cannot apply action: no valid context",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    error=context["error"]
                )
            
            binary_view = self.context_service._binary_view
            function_address = context["offset"]
            
            # Apply the specific action
            if proposal.action_type == ActionType.RENAME_FUNCTION:
                return self._apply_rename_function(binary_view, function_address, proposal)
            elif proposal.action_type == ActionType.RENAME_VARIABLE:
                return self._apply_rename_variable(binary_view, function_address, proposal)
            elif proposal.action_type == ActionType.RETYPE_VARIABLE:
                return self._apply_retype_variable(binary_view, function_address, proposal)
            elif proposal.action_type == ActionType.AUTO_CREATE_STRUCT:
                return self._apply_auto_create_struct(binary_view, function_address, proposal)
            else:
                return ActionResult(
                    success=False,
                    message=f"Unknown action type: {proposal.action_type}",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    error="Unknown action type"
                )
                
        except Exception as e:
            log.log_error(f"Error applying action: {e}")
            return ActionResult(
                success=False,
                message=f"Failed to apply action: {str(e)}",
                action_type=proposal.action_type,
                target=proposal.target,
                error=str(e)
            )
    
    # Helper methods for LLM-driven actions
    def validate_function_name(self, current_name: str, suggested_name: str) -> bool:
        """Validate that a function rename is reasonable"""
        try:
            # Basic validation rules
            if not suggested_name or len(suggested_name) < 3:
                return False
            
            # Check for valid C identifier
            if not suggested_name.replace('_', '').replace('-', '').isalnum():
                return False
            
            # Don't rename to same name
            if current_name == suggested_name:
                return False
            
            return True
            
        except Exception:
            return False
    
    def validate_variable_name(self, current_name: str, suggested_name: str) -> bool:
        """Validate that a variable rename is reasonable"""
        try:
            # Basic validation rules
            if not suggested_name or len(suggested_name) < 2:
                return False
            
            # Check for valid C identifier
            if not suggested_name.replace('_', '').isalnum():
                return False
            
            # Don't rename to same name
            if current_name == suggested_name:
                return False
            
            return True
            
        except Exception:
            return False
    
    def validate_variable_type(self, current_type: str, suggested_type: str) -> bool:
        """Validate that a variable retype is reasonable"""
        try:
            # Basic validation
            if not suggested_type or len(suggested_type) < 3:
                return False
            
            # Don't retype to same type
            if current_type == suggested_type:
                return False
            
            # Could add more sophisticated type validation here
            return True
            
        except Exception:
            return False
    
    # Action application methods
    def _apply_rename_function(self, binary_view: BinaryView, function_address: int, proposal: ActionProposal) -> ActionResult:
        """Apply function rename"""
        try:
            functions = binary_view.get_functions_containing(function_address)
            if not functions:
                return ActionResult(
                    success=False,
                    message=f"No function found at address {hex(function_address)}",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    error="Function not found"
                )
            
            function = functions[0]
            old_name = function.name
            new_name = proposal.proposed_value
            
            # Apply the change directly without transactions to avoid analysis conflicts
            function.name = new_name

            # Force completion of any pending analysis
            binary_view.update_analysis_and_wait()

            # Record LLM rename for provenance tracking
            try:
                from .analysis_db_service import AnalysisDBService
                db = AnalysisDBService()
                binary_hash = self._get_binary_hash(binary_view)
                if binary_hash:
                    db.record_llm_rename(binary_hash, function_address, 'function', new_name)
            except Exception as e:
                log.log_warn(f"Failed to record LLM rename (non-fatal): {e}")

            return ActionResult(
                success=True,
                message=f"Renamed function from '{old_name}' to '{new_name}'",
                action_type=proposal.action_type,
                target=proposal.target,
                old_value=old_name,
                new_value=new_name
            )
            
        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to rename function: {str(e)}",
                action_type=proposal.action_type,
                target=proposal.target,
                error=str(e)
            )
    
    def _apply_rename_variable(self, binary_view: BinaryView, function_address: int, proposal: ActionProposal) -> ActionResult:
        """Apply variable rename (supports both local function variables and global data symbols)"""
        try:
            var_name = proposal.target
            new_name = proposal.proposed_value

            # 1. Try local variable in current function first
            functions = binary_view.get_functions_containing(function_address)
            target_var = None
            if functions:
                function = functions[0]
                for var in function.vars:
                    if var.name == var_name:
                        target_var = var
                        break

            if target_var is not None:
                old_name = target_var.name
                target_var.name = new_name
                binary_view.update_analysis_and_wait()

                try:
                    from .analysis_db_service import AnalysisDBService
                    db = AnalysisDBService()
                    binary_hash = self._get_binary_hash(binary_view)
                    if binary_hash:
                        db.record_llm_rename(binary_hash, function_address, 'variable', new_name)
                except Exception as e:
                    log.log_warn(f"Failed to record LLM rename (non-fatal): {e}")

                return ActionResult(
                    success=True,
                    message=f"Renamed variable from '{old_name}' to '{new_name}'",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    old_value=old_name,
                    new_value=new_name
                )

            # 2. Fallback: try global data symbol on the BinaryView
            global_addr, sym_type = self._resolve_global_symbol(binary_view, var_name)
            if global_addr is not None:
                binary_view.define_user_symbol(Symbol(sym_type, global_addr, new_name))
                binary_view.update_analysis_and_wait()

                try:
                    from .analysis_db_service import AnalysisDBService
                    db = AnalysisDBService()
                    binary_hash = self._get_binary_hash(binary_view)
                    if binary_hash:
                        db.record_llm_rename(binary_hash, global_addr, 'variable', new_name)
                except Exception as e:
                    log.log_warn(f"Failed to record LLM rename (non-fatal): {e}")

                return ActionResult(
                    success=True,
                    message=f"Renamed global variable '{var_name}' ({hex(global_addr)}) to '{new_name}'",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    old_value=var_name,
                    new_value=new_name
                )

            return ActionResult(
                success=False,
                message=f"Variable '{var_name}' not found in function or global symbols",
                action_type=proposal.action_type,
                target=proposal.target,
                error="Variable not found"
            )
            
        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to rename variable: {str(e)}",
                action_type=proposal.action_type,
                target=proposal.target,
                error=str(e)
            )
    
    def _apply_retype_variable(self, binary_view: BinaryView, function_address: int, proposal: ActionProposal) -> ActionResult:
        """Apply variable retype (supports both local function variables and global data variables)"""
        try:
            var_name = proposal.target
            new_type_str = proposal.proposed_value

            # Parse the new type first
            try:
                parsed_type = binary_view.parse_type_string(new_type_str)[0]
            except Exception as e:
                return ActionResult(
                    success=False,
                    message=f"Failed to parse type '{new_type_str}': {str(e)}",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    error=f"Type parsing failed: {str(e)}"
                )

            # 1. Try local variable in current function first
            functions = binary_view.get_functions_containing(function_address)
            target_var = None
            if functions:
                function = functions[0]
                for var in function.vars:
                    if var.name == var_name:
                        target_var = var
                        break

            if target_var is not None:
                old_type = str(target_var.type)
                target_var.type = parsed_type
                binary_view.update_analysis_and_wait()

                return ActionResult(
                    success=True,
                    message=f"Changed type of variable '{var_name}' from '{old_type}' to '{new_type_str}'",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    old_value=old_type,
                    new_value=new_type_str
                )

            # 2. Fallback: try global data variable on the BinaryView
            global_addr, _ = self._resolve_global_symbol(binary_view, var_name)
            if global_addr is not None:
                existing_data_var = binary_view.get_data_var_at(global_addr)
                old_type = str(existing_data_var.type) if existing_data_var else "unknown"
                binary_view.define_user_data_var(global_addr, parsed_type)
                binary_view.update_analysis_and_wait()

                return ActionResult(
                    success=True,
                    message=f"Changed type of global variable '{var_name}' ({hex(global_addr)}) from '{old_type}' to '{new_type_str}'",
                    action_type=proposal.action_type,
                    target=proposal.target,
                    old_value=old_type,
                    new_value=new_type_str
                )

            return ActionResult(
                success=False,
                message=f"Variable '{var_name}' not found in function or global symbols",
                action_type=proposal.action_type,
                target=proposal.target,
                error="Variable not found"
            )
            
        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to retype variable: {str(e)}",
                action_type=proposal.action_type,
                target=proposal.target,
                error=str(e)
            )
    
    def _apply_auto_create_struct(self, binary_view: BinaryView, function_address: int, proposal: ActionProposal) -> ActionResult:
        """Apply automatic struct creation"""
        # For now, return not implemented
        return ActionResult(
            success=False,
            message="Auto create struct not yet implemented",
            action_type=proposal.action_type,
            target=proposal.target,
            error="Not implemented"
        )
    
    # Binary Ninja integration helpers
    def get_current_function(self):
        """Get the current function object for analysis"""
        try:
            context = self.context_service.get_current_context()
            if context.get("error"):
                return None
            
            binary_view = self.context_service._binary_view
            function_address = context["offset"]
            functions = binary_view.get_functions_containing(function_address)
            
            return functions[0] if functions else None
            
        except Exception as e:
            log.log_error(f"Error getting current function: {e}")
            return None